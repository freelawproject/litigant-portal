# Pilot source documents (local archive)

Local archive of everything court partners give us: forms, instruction guides,
decision trees, project documents, and tester feedback. The curated part backs
the Topic Flow corpus; the rest stays in each court's `_local/` folder.

**The corpus is `litigant_portal/corpus/`.** It is read by `app/selectors/corpus.py` and
synced to database rows by `sync_corpus`; the public flow pages and the chat assistant
both render from those rows.

**A court's curated sources travel with the repo; the rest stays local.** The
files needed to update or rebuild a court's corpus (the partner's rules, guides
and handouts, plus our decision tree for the flow) are tracked, so any machine
can pick the work up. Everything else from a delivery (the original zip,
project documents, duplicates, files the corpus doesn't draw on) goes in that
court's `_local/` folder, which git ignores.

- Arizona and Franklin County are tracked this way. North Dakota is still
  local-only, because `.gitignore` re-includes one court at a time.
- They are the partner's documents, kept exactly as delivered: git stores
  them as binary (`.gitattributes`), the prettier and trailing-whitespace
  hooks skip `pilot-sources/`, and the large-file hook skips the partner
  file types there.
- Court partners deliver them by uploading to a shared Google Drive; this
  directory holds our copy of those uploads.

## Structure

Mirror the corpus keys — one directory per court, then per topic:

```
pilot-sources/
  <court-slug>/            # matches metadata.court, e.g. north-dakota
    <topic-slug>/          # matches the topic, e.g. adult-name-change
      *.docx, *.pdf …      # the files exactly as the partner delivered them
      SOURCE.md            # optional: Drive link, date received, who uploaded
    _local/                # ignored: the rest of a delivery
```

Example:

```
pilot-sources/north-dakota/adult-name-change/
  Instructions for a name change adult.docx
  Petition name change adult.docx
  …
```

## Using it

1. Drop the partner's uploaded files under the right `<court>/<topic>/`.
2. Author or correct the corpus against them, in whichever tree you are targeting — see the
   two-tree note above, and `CLAUDE.md` under Content style.
3. Note provenance (a `SOURCE.md` with the Drive link + date) so a later reader
   knows where a batch came from and how current it is.
