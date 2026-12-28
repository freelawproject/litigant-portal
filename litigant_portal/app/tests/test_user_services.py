"""Unit tests for the user identity services (services/user.py).

These exercise the core logic directly — no HTTP client, no login flow.
The login path through the answers page is covered by
test_anonymous_answers.py.
"""

from unittest import mock

import pytest
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from litigant_portal.app.models import (
    ChatMessage,
    ChatThread,
    FlowViewState,
    Topic,
    TopicFlow,
    UserIdentity,
    UserUpload,
    Variable,
    VariableAnswer,
)
from litigant_portal.app.services.user import (
    _identities_lock,
    user_identities_delete,
    user_identity_anonymous_settle,
    user_identity_delete_anonymous,
    user_identity_ensure,
    user_identity_merge,
    user_identity_merge_anonymous,
)

User = get_user_model()


@pytest.mark.postgres
class IdentitiesDeleteTests(TestCase):
    def setUp(self):
        self.gone = UserIdentity.objects.create(session_key="gone")
        self.thread = ChatThread.objects.create(identity=self.gone)
        self.upload = self._upload(self.gone, "uploads/x/notes.txt")
        self.answer = VariableAnswer.objects.create(
            identity=self.gone,
            variable=Variable.objects.create(name="city"),
            value="Fargo",
        )
        self.kept = UserIdentity.objects.create(session_key="kept")
        self.kept_upload = self._upload(self.kept, "uploads/y/keep.txt")
        storage = UserUpload._meta.get_field("file").storage
        patcher = mock.patch.object(storage, "delete")
        self.addCleanup(patcher.stop)
        self.storage_delete = patcher.start()

    def _upload(self, identity, path):
        return UserUpload.objects.create(
            identity=identity,
            file=path,
            name=path.rsplit("/", 1)[-1],
            content_type="text/plain",
            size=5,
        )

    def _delete(self):
        with self.captureOnCommitCallbacks(execute=True):
            return user_identities_delete(
                identities=UserIdentity.objects.filter(pk=self.gone.pk)
            )

    def test_deletes_identities_and_what_they_own(self):
        self.assertEqual(self._delete(), (1, 1, 1))
        self.assertFalse(UserIdentity.objects.filter(pk=self.gone.pk).exists())
        self.assertFalse(ChatThread.objects.filter(pk=self.thread.pk).exists())
        self.assertFalse(UserUpload.objects.filter(pk=self.upload.pk).exists())
        self.assertFalse(
            VariableAnswer.objects.filter(pk=self.answer.pk).exists()
        )

    def test_removes_stored_files_after_commit(self):
        self._delete()
        self.storage_delete.assert_called_once_with("uploads/x/notes.txt")

    def test_leaves_other_identities_alone(self):
        self._delete()
        self.assertTrue(UserIdentity.objects.filter(pk=self.kept.pk).exists())
        self.assertTrue(
            UserUpload.objects.filter(pk=self.kept_upload.pk).exists()
        )

    def test_locks_identities_then_their_threads(self):
        with CaptureQueriesContext(connection) as queries:
            self._delete()
        locked = [
            q["sql"]
            for q in queries.captured_queries
            if "FOR UPDATE" in q["sql"]
        ]
        self.assertEqual(len(locked), 2)
        self.assertIn(UserIdentity._meta.db_table, locked[0])
        self.assertIn(ChatThread._meta.db_table, locked[1])

    def test_identity_that_stops_matching_under_lock_is_kept(self):
        def lock_then_chat(identities):
            pks = _identities_lock(identities)
            ChatMessage.objects.create(
                thread=self.thread, data={"role": "user", "content": "hi"}
            )
            return pks

        quiet = UserIdentity.objects.filter(pk=self.gone.pk).exclude(
            chat_threads__messages__isnull=False
        )
        with (
            mock.patch(
                "litigant_portal.app.services.user._identities_lock",
                side_effect=lock_then_chat,
            ),
            self.captureOnCommitCallbacks(execute=True),
        ):
            result = user_identities_delete(identities=quiet)
        self.assertEqual(result, (0, 0, 0))
        self.assertTrue(UserIdentity.objects.filter(pk=self.gone.pk).exists())
        self.assertTrue(UserUpload.objects.filter(pk=self.upload.pk).exists())
        self.storage_delete.assert_not_called()

    def test_empty_queryset_deletes_nothing(self):
        result = user_identities_delete(identities=UserIdentity.objects.none())
        self.assertEqual(result, (0, 0, 0))
        self.assertEqual(UserIdentity.objects.count(), 2)


@pytest.mark.postgres
class IdentityEnsureTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="u", password="p")

    def test_creates_identity_when_missing(self):
        identity = user_identity_ensure(user=self.user)
        self.assertEqual(identity.user, self.user)
        self.assertEqual(identity.session_key, "")

    def test_returns_existing_identity_without_duplicating(self):
        existing = UserIdentity.objects.create(user=self.user)
        self.assertEqual(user_identity_ensure(user=self.user), existing)
        self.assertEqual(
            UserIdentity.objects.filter(user=self.user).count(), 1
        )


@pytest.mark.postgres
class IdentityMergeTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="u", password="p")
        self.target = UserIdentity.objects.create(user=self.user)
        self.anon = UserIdentity.objects.create(session_key="abc123")

    def test_migrates_chat_threads_and_uploads(self):
        thread = ChatThread.objects.create(identity=self.anon)
        upload = UserUpload.objects.create(
            identity=self.anon,
            file="uploads/x/notes.txt",
            name="notes.txt",
            content_type="text/plain",
            size=5,
        )
        user_identity_merge(
            source_identity=self.anon, target_identity=self.target
        )
        thread.refresh_from_db()
        upload.refresh_from_db()
        self.assertEqual(thread.identity, self.target)
        self.assertEqual(upload.identity, self.target)
        # The stored path is identity-free, so the merge never touches it.
        self.assertEqual(upload.file.name, "uploads/x/notes.txt")

    def test_locks_the_source_and_its_threads_before_moving_anything(self):
        ChatThread.objects.create(identity=self.anon)
        with CaptureQueriesContext(connection) as queries:
            user_identity_merge(
                source_identity=self.anon, target_identity=self.target
            )
        sql = [q["sql"] for q in queries.captured_queries]
        locked = [s for s in sql if "FOR UPDATE" in s]
        self.assertEqual(len(locked), 2)
        self.assertIn(UserIdentity._meta.db_table, locked[0])
        self.assertIn(ChatThread._meta.db_table, locked[1])
        first_move = next(
            i for i, s in enumerate(sql) if s.startswith("UPDATE")
        )
        self.assertLess(sql.index(locked[1]), first_move)

    def test_a_source_deleted_under_lock_moves_nothing(self):
        ChatThread.objects.create(identity=self.anon)

        def lock_then_lose(identities):
            _identities_lock(identities)
            return []

        with mock.patch(
            "litigant_portal.app.services.user._identities_lock",
            side_effect=lock_then_lose,
        ):
            user_identity_merge(
                source_identity=self.anon, target_identity=self.target
            )
        self.assertEqual(
            ChatThread.objects.filter(identity=self.anon).count(), 1
        )
        self.assertFalse(
            ChatThread.objects.filter(identity=self.target).exists()
        )


@pytest.mark.postgres
class IdentityMergeVariableAnswerTests(TestCase):
    """Answers follow the identity on login, target winning any conflict."""

    def setUp(self):
        self.user = User.objects.create_user(username="u", password="p")
        self.target = UserIdentity.objects.create(user=self.user)
        self.anon = UserIdentity.objects.create(session_key="abc123")
        self.first_name = Variable.objects.create(name="first_name")
        self.city = Variable.objects.create(name="city")

    def _answer(self, identity, variable, value, reviewed=False):
        return VariableAnswer.objects.create(
            identity=identity,
            variable=variable,
            value=value,
            reviewed=reviewed,
        )

    def _merge(self):
        user_identity_merge(
            source_identity=self.anon, target_identity=self.target
        )

    def test_answers_migrate_with_value_and_reviewed_intact(self):
        confirmed = self._answer(
            self.anon, self.first_name, "Ada", reviewed=True
        )
        unconfirmed = self._answer(self.anon, self.city, "Fargo")

        self._merge()

        confirmed.refresh_from_db()
        unconfirmed.refresh_from_db()
        self.assertEqual(confirmed.identity, self.target)
        self.assertEqual(confirmed.value, "Ada")
        self.assertTrue(confirmed.reviewed)
        self.assertEqual(unconfirmed.identity, self.target)
        self.assertFalse(unconfirmed.reviewed)
        self.assertFalse(UserIdentity.objects.filter(pk=self.anon.pk).exists())

    def test_conflict_keeps_the_target_answer(self):
        # Source is the confirmed one, so a source overwrite would be visible
        # in both value and reviewed.
        self._answer(self.anon, self.first_name, "Guest", reviewed=True)
        kept = self._answer(self.target, self.first_name, "Ada")

        self._merge()

        kept.refresh_from_db()
        self.assertEqual(kept.value, "Ada")
        self.assertFalse(kept.reviewed)
        self.assertEqual(
            VariableAnswer.objects.filter(variable=self.first_name).count(), 1
        )

    def test_conflict_does_not_block_a_sibling_answer(self):
        self._answer(self.anon, self.first_name, "Guest")
        self._answer(self.target, self.first_name, "Ada")
        moved = self._answer(self.anon, self.city, "Fargo")

        self._merge()

        moved.refresh_from_db()
        self.assertEqual(moved.identity, self.target)
        self.assertEqual(VariableAnswer.objects.count(), 2)

    def test_log_reports_the_migrated_answer_count(self):
        self._answer(self.anon, self.first_name, "Ada")
        self._answer(self.target, self.city, "Fargo")
        self._answer(self.anon, self.city, "Bismarck")

        with self.assertLogs(
            "litigant_portal.app.services.user", level="INFO"
        ) as logs:
            self._merge()

        # Only the non-conflicting answer counts as migrated.
        self.assertIn("1 answer(s)", logs.output[0])


@pytest.mark.postgres
class IdentityAbsorbAnonymousTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="u", password="p")

    def test_noop_when_no_anonymous_identity(self):
        user_identity_merge_anonymous(user=self.user, session_key="missing")
        self.assertFalse(UserIdentity.objects.filter(user=self.user).exists())

    def test_ignores_logged_in_identity_sharing_the_session_key(self):
        # A user-owned identity must never be treated as anonymous, even if it
        # somehow shares the session key — guards the user__isnull filter.
        UserIdentity.objects.create(user=self.user, session_key="abc123")
        user_identity_merge_anonymous(user=self.user, session_key="abc123")
        self.assertEqual(
            UserIdentity.objects.filter(user=self.user).count(), 1
        )


@pytest.mark.postgres
class IdentityDeleteAnonymousTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="u", password="p")
        self.anon = UserIdentity.objects.create(session_key="abc123")
        VariableAnswer.objects.create(
            identity=self.anon,
            variable=Variable.objects.create(name="city"),
            value="Fargo",
        )
        ChatThread.objects.create(identity=self.anon).messages.create(
            data={"role": "user", "content": "Help"}
        )
        UserUpload.objects.create(
            identity=self.anon,
            file="uploads/x/notes.txt",
            name="notes.txt",
            content_type="text/plain",
            size=5,
        )
        storage = UserUpload._meta.get_field("file").storage
        patcher = mock.patch.object(storage, "delete")
        self.addCleanup(patcher.stop)
        self.storage_delete = patcher.start()

    def test_deletes_the_identity_and_returns_what_it_held(self):
        with self.captureOnCommitCallbacks(execute=True):
            counts = user_identity_delete_anonymous(
                user=self.user, session_key="abc123"
            )
        self.assertEqual(counts, {"answers": 1, "threads": 1, "uploads": 1})
        self.assertFalse(UserIdentity.objects.filter(pk=self.anon.pk).exists())
        self.assertFalse(VariableAnswer.objects.exists())
        self.storage_delete.assert_called_once_with("uploads/x/notes.txt")

    def test_noop_when_no_anonymous_identity(self):
        counts = user_identity_delete_anonymous(
            user=self.user, session_key="missing"
        )
        self.assertEqual(counts, {"answers": 0, "threads": 0, "uploads": 0})
        self.assertTrue(UserIdentity.objects.filter(pk=self.anon.pk).exists())
        self.storage_delete.assert_not_called()

    def test_ignores_logged_in_identity_sharing_the_session_key(self):
        mine = UserIdentity.objects.create(
            user=self.user, session_key="abc123"
        )
        user_identity_delete_anonymous(user=self.user, session_key="abc123")
        self.assertTrue(UserIdentity.objects.filter(pk=mine.pk).exists())

    def test_log_names_the_user_and_the_counts(self):
        with self.assertLogs(
            "litigant_portal.app.services.user", level="INFO"
        ) as logs:
            user_identity_delete_anonymous(
                user=self.user, session_key="abc123"
            )
        self.assertIn(
            f"for user {self.user.pk}: 1 answer(s), 1 thread(s), 1 upload(s)",
            logs.output[0],
        )


@pytest.mark.postgres
class IdentityAnonymousSettleTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="u", password="p")

    def _settle(self, session_key="abc123"):
        return user_identity_anonymous_settle(
            user=self.user, session_key=session_key
        )

    def test_returns_what_a_pending_identity_holds_and_keeps_it(self):
        anon = UserIdentity.objects.create(session_key="abc123")
        ChatThread.objects.create(identity=anon).messages.create(
            data={"role": "user", "content": "Help"}
        )
        counts = self._settle()
        self.assertEqual(counts, {"answers": 0, "threads": 1, "uploads": 0})
        self.assertTrue(UserIdentity.objects.filter(pk=anon.pk).exists())

    def test_deletes_an_identity_that_holds_nothing(self):
        empty = UserIdentity.objects.create(session_key="abc123")
        counts = self._settle()
        self.assertEqual(counts, {"answers": 0, "threads": 0, "uploads": 0})
        self.assertFalse(UserIdentity.objects.filter(pk=empty.pk).exists())

    def test_all_zero_on_a_miss(self):
        counts = self._settle(session_key="missing")
        self.assertEqual(counts, {"answers": 0, "threads": 0, "uploads": 0})

    def test_leaves_out_answers_the_account_already_gave(self):
        anon = UserIdentity.objects.create(session_key="abc123")
        mine = UserIdentity.objects.create(user=self.user)
        name = Variable.objects.create(name="first_name")
        city = Variable.objects.create(name="city")
        VariableAnswer.objects.create(identity=anon, variable=name, value="G")
        VariableAnswer.objects.create(identity=anon, variable=city, value="F")
        VariableAnswer.objects.create(identity=mine, variable=name, value="A")
        counts = self._settle()
        self.assertEqual(counts, {"answers": 1, "threads": 0, "uploads": 0})

    def test_an_identity_with_only_overlapping_answers_holds_nothing(self):
        anon = UserIdentity.objects.create(session_key="abc123")
        mine = UserIdentity.objects.create(user=self.user)
        name = Variable.objects.create(name="first_name")
        VariableAnswer.objects.create(identity=anon, variable=name, value="G")
        VariableAnswer.objects.create(identity=mine, variable=name, value="A")
        counts = self._settle()
        self.assertEqual(counts, {"answers": 0, "threads": 0, "uploads": 0})
        self.assertFalse(UserIdentity.objects.filter(pk=anon.pk).exists())
        self.assertEqual(VariableAnswer.objects.get().value, "A")

    def _finished(self, identity, signature="a"):
        topic, _ = Topic.objects.get_or_create(
            slug="name-change", defaults={"title": "Name change"}
        )
        flow, _ = TopicFlow.objects.get_or_create(
            topic=topic, slug="standard", defaults={"name": "Standard"}
        )
        return FlowViewState.objects.create(
            identity=identity, flow=flow, viewed={"overview": signature}
        )

    def test_finished_sections_alone_move_to_the_account(self):
        anon = UserIdentity.objects.create(session_key="abc123")
        view = self._finished(anon)
        counts = self._settle()
        self.assertEqual(counts, {"answers": 0, "threads": 0, "uploads": 0})
        self.assertFalse(UserIdentity.objects.filter(pk=anon.pk).exists())
        view.refresh_from_db()
        self.assertEqual(view.identity.user, self.user)
        self.assertEqual(view.viewed, {"overview": "a"})

    def test_finished_sections_move_when_every_answer_overlaps(self):
        anon = UserIdentity.objects.create(session_key="abc123")
        mine = UserIdentity.objects.create(user=self.user)
        name = Variable.objects.create(name="first_name")
        VariableAnswer.objects.create(identity=anon, variable=name, value="G")
        VariableAnswer.objects.create(identity=mine, variable=name, value="A")
        view = self._finished(anon)
        self._settle()
        self.assertFalse(UserIdentity.objects.filter(pk=anon.pk).exists())
        view.refresh_from_db()
        self.assertEqual(view.identity, mine)
        self.assertEqual(VariableAnswer.objects.get().value, "A")

    def test_the_account_keeps_its_own_finished_sections(self):
        anon = UserIdentity.objects.create(session_key="abc123")
        mine = UserIdentity.objects.create(user=self.user)
        self._finished(anon, signature="a")
        self._finished(mine, signature="b")
        self._settle()
        self.assertFalse(UserIdentity.objects.filter(pk=anon.pk).exists())
        view = FlowViewState.objects.get()
        self.assertEqual(view.identity, mine)
        self.assertEqual(view.viewed, {"overview": "b"})

    def test_locks_an_account_identity_created_after_the_lookup(self):
        anon = UserIdentity.objects.create(session_key="abc123")
        mine = UserIdentity.objects.create(user=self.user)
        view = self._finished(anon)
        locked = []

        def lock(identities):
            pks = _identities_lock(identities)
            locked.extend(pks)
            return pks

        with (
            mock.patch(
                "litigant_portal.app.services.user.user_identity_find",
                return_value=None,
            ),
            mock.patch(
                "litigant_portal.app.services.user._identities_lock",
                side_effect=lock,
            ),
        ):
            self._settle()
        self.assertIn(mine.pk, locked)
        view.refresh_from_db()
        self.assertEqual(view.identity, mine)

    def test_finished_sections_wait_for_the_choice_when_there_is_work(self):
        anon = UserIdentity.objects.create(session_key="abc123")
        ChatThread.objects.create(identity=anon).messages.create(
            data={"role": "user", "content": "Help"}
        )
        view = self._finished(anon)
        counts = self._settle()
        self.assertEqual(counts, {"answers": 0, "threads": 1, "uploads": 0})
        view.refresh_from_db()
        self.assertEqual(view.identity, anon)

    def test_counts_after_locking_so_a_late_write_keeps_the_identity(self):
        empty = UserIdentity.objects.create(session_key="abc123")

        def lock_then_chat(identities):
            pks = _identities_lock(identities)
            ChatThread.objects.create(identity=empty).messages.create(
                data={"role": "user", "content": "Help"}
            )
            return pks

        with mock.patch(
            "litigant_portal.app.services.user._identities_lock",
            side_effect=lock_then_chat,
        ):
            counts = self._settle()
        self.assertEqual(counts, {"answers": 0, "threads": 1, "uploads": 0})
        self.assertTrue(UserIdentity.objects.filter(pk=empty.pk).exists())
