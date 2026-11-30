from django.utils import timezone

from litigant_portal.agents.base import Tool, ToolOutput
from litigant_portal.agents.tools.load_topic_flow import topic_flow_from_path


def _flow_variables(flow) -> list:
    """The flow's interview variables in page order, without duplicates."""
    seen = set()
    variables = []
    pages = flow.interview_pages.prefetch_related(
        "variables__variable__asked_when"
    )
    for page in pages:
        for placement in page.variables.all():
            variable = placement.variable
            if variable.name in seen:
                continue
            seen.add(variable.name)
            variables.append(variable)
    return variables


class ReviewFacts(Tool):
    """Show the user a card to review and confirm their saved facts.

    Call this when all the facts the active topic flow needs are saved,
    or whenever the user asks to review their answers, finish up, or fill
    out their forms. This tool takes no fact names and no values: the
    card is built from the user's stored answers, and only the user can
    confirm them (you cannot confirm facts). The result tells you which
    required facts are still missing, if any.
    """

    tool_call_template = "tools/review_facts_call.html"
    tool_result_template = "tools/review_facts_result.html"
    render_after_reply = True

    def __call__(self, *, thread_id) -> ToolOutput:
        from litigant_portal.app.models import ChatThread
        from litigant_portal.app.selectors.chat_engine import (
            chat_thread_identity_get,
        )
        from litigant_portal.app.selectors.topic_flow import (
            topic_flow_url,
            topic_flow_url_kwargs,
            variable_answer_list,
        )
        from litigant_portal.app.services.docassemble import (
            interview_launch_url,
        )
        from litigant_portal.app.topic_flow.prefill import (
            flow_interview_target,
        )

        thread = ChatThread.objects.get(id=thread_id)
        path = (thread.state or {}).get("active_topic_flow")
        # The card reads the interview pages and a few row fields;
        # _flow_variables fetches the pages itself.
        flow = topic_flow_from_path(path, graph=False) if path else None
        if flow is None:
            return ToolOutput(
                result=(
                    "Error: no active topic flow. Load the topic flow that "
                    "matches the user's situation first."
                )
            )

        identity = chat_thread_identity_get(thread_id=thread_id)
        # Stamped before the read: the confirm endpoint refuses rows written
        # after it, so a value this card never showed cannot be confirmed.
        as_of = timezone.now()
        answers = {
            a.variable.name: a
            for a in variable_answer_list(
                identity=identity, answered_only=True
            )
        }
        values = {name: a.value for name, a in answers.items()}

        facts = []
        missing = []
        for variable in _flow_variables(flow):
            answer = answers.get(variable.name)
            if answer is not None:
                facts.append(
                    {
                        "name": variable.name,
                        "label": variable.label or variable.name,
                        "display_value": answer.display_value,
                        "reviewed": answer.reviewed,
                        "evidence": answer.evidence,
                    }
                )
            elif variable.required and variable.is_asked(values):
                missing.append(
                    {
                        "name": variable.name,
                        "label": variable.label or variable.name,
                    }
                )

        # Same launch check as the guided page's packet section; no page
        # means no interview to launch from it.
        page = topic_flow_url_kwargs(flow) or {}
        target = flow_interview_target(flow) if page else None
        interview_available = bool(target and interview_launch_url(target[0]))

        result = "The review card is now shown to the user."
        if missing:
            result += " Still missing required facts: " + ", ".join(
                m["name"] for m in missing
            )
        else:
            result += " No required facts are missing."
        result += " Only the user can confirm facts, using the card's button."

        return ToolOutput(
            result=result,
            render_data={
                "facts": facts,
                "missing": missing,
                "confirm_names": [f["name"] for f in facts],
                "as_of": as_of.isoformat(),
                "all_reviewed": bool(facts)
                and all(f["reviewed"] for f in facts),
                "court": page.get("court"),
                "topic": page.get("topic"),
                "role": page.get("role"),
                # The guided page's link: its short topic address when the
                # topic has one flow (#1283).
                "page_url": topic_flow_url(flow) if page else "",
                "interview_available": interview_available,
            },
        )
