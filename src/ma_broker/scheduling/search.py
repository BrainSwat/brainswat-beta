"""F87: find a conversation by what was said in it. The operator's own search: no Brain route or MCP tool has it.

Searched is what the conversation shows as said: titles, the operator's messages, goals and requests to one agent, the
Brain's replies and reports. Words are found by `LIKE`, since Chinese words are often two characters long, which the
tokenizers of FTS5 do not find. 50,000 messages in 500 conversations take about 0.3 s, on a connection of its own:
neither the event loop nor the lock of the shared connection waits for it.
"""

from __future__ import annotations

from typing import Any

from ma_broker.scheduling.conversations import FEED_TEXT_LIMIT, OPERATOR_IDS, operator_words
from ma_broker.scheduling.task_undo import HELPER_PREFIX

QUERY_LIMIT = 200
TITLE_HITS = 8
SAID_HITS = 40
HITS_PER_CONVERSATION = 5
_BEFORE, _EXCERPT = 24, 160

_OPERATORS = ", ".join(f"'{name}'" for name in OPERATOR_IDS)
# Everything said in a project, each with where the feed has it (a message or an event). A turn's last message that only
# repeats its reply is folded away in the feed, so it is no hit either.
_SAID = f"""
    SELECT m.message_id, NULL AS seq, m.rowid AS nth, c.conversation_id, m.created_at AS at, m.direction = 'to_brain' AS mine, m.text
    FROM conversations c JOIN brain_messages m ON m.conversation_id = c.conversation_id
    WHERE c.project_id = :project AND NOT COALESCE(json_extract(m.steps_json, '$.after_reply'), 0)
  UNION ALL
    SELECT NULL, e.seq, e.seq, c.conversation_id, e.occurred_at, 1, r.goal
    FROM conversations c JOIN runs r ON r.conversation_id = c.conversation_id
    JOIN events e ON e.run_id = r.run_id AND e.event_type = 'run.started'
    WHERE c.project_id = :project AND r.started_from_message_id IS NULL
      AND json_extract(e.event_json, '$.actor.id') = 'operator'
      AND NOT COALESCE(json_extract(e.event_json, '$.payload.direct'), 0)
  UNION ALL
    SELECT NULL, e.seq, e.seq, c.conversation_id, e.occurred_at, 1, CASE WHEN json_extract(e.event_json, '$.attempt_no')
      THEN COALESCE(json_extract(e.event_json, '$.payload.message'), json_extract(e.event_json, '$.payload.said'))
      WHEN substr(t.task_id, 1, {len(HELPER_PREFIX)}) = '{HELPER_PREFIX}' THEN json_extract(t.spec_json, '$.title')
      ELSE json_extract(t.spec_json, '$.objective.summary') END
    FROM conversations c JOIN runs r ON r.conversation_id = c.conversation_id JOIN tasks t ON t.run_id = r.run_id
    JOIN events e ON e.task_id = t.task_id AND e.event_type = 'task.created'
    WHERE c.project_id = :project AND json_extract(e.event_json, '$.actor.id') IN ({_OPERATORS})
  UNION ALL
    SELECT NULL, e.seq, e.seq, c.conversation_id, p.created_at, 0, p.title || char(10) || p.summary_md
    FROM conversations c JOIN runs r ON r.conversation_id = c.conversation_id
    JOIN milestone_reports p ON p.run_id = r.run_id
    JOIN events e ON e.run_id = r.run_id AND e.event_type = 'run.milestone_report'
      AND json_extract(e.event_json, '$.payload.report_id') = p.report_id
    WHERE c.project_id = :project
"""


def search_terms(text: str) -> list[str]:
    return list(dict.fromkeys(text[:QUERY_LIMIT].split()))[:8]


def _like(term: str) -> str:
    return "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _where(column: str, terms: list[str]) -> str:
    return " AND ".join(f"{column} LIKE :term{i} ESCAPE '\\'" for i in range(len(terms)))


def excerpt(text: str, terms: list[str]) -> str:
    """The words around the first match, on one line."""
    line = " ".join(text.split())
    low = line.lower()
    whole = low.find(" ".join(terms).lower())
    first = whole if whole >= 0 else min((at for term in terms if (at := low.find(term.lower())) >= 0), default=0)
    start = max(first - _BEFORE, 0)
    return ("…" if start else "") + line[start:start + _EXCERPT] + ("…" if len(line) > start + _EXCERPT else "")


class SearchMixin:
    def search_conversations(self, project_id: str, text: str) -> dict[str, Any]:
        """Conversations by title, and what was said in them: first where the words stand together, then the newest. Runs off
        the event loop."""
        terms = search_terms(text)
        if not terms:
            return {"conversations": [], "said": [], "more": False}
        params = {"project": project_id, "whole": _like(" ".join(terms)), **{f"term{i}": _like(term) for i, term in enumerate(terms)}}
        with self.storage.reading() as conn:
            named = [dict(row) for row in conn.execute(
                "SELECT conversation_id, title, archived_at, updated_at AS at FROM conversations"
                f" WHERE project_id = :project AND {_where('title', terms)} ORDER BY updated_at DESC LIMIT {TITLE_HITS}",
                params,
            )]
            rows = conn.execute(
                f"SELECT s.*, c.title, c.archived_at FROM ({_SAID}) s JOIN conversations c USING (conversation_id)"
                f" WHERE {_where('s.text', terms)} ORDER BY s.text LIKE :whole ESCAPE '\\' DESC, s.at DESC, s.nth DESC", params,
            )
            said, seen, more = [], {}, False
            for row in rows:
                words = row["text"]
                if row["seq"] and row["mine"]:
                    words = operator_words(words)[:FEED_TEXT_LIMIT]
                    if not all(term.lower() in words.lower() for term in terms):
                        continue  # it is in what the feed leaves out
                if seen.get(row["conversation_id"], 0) >= HITS_PER_CONVERSATION:
                    continue
                if len(said) == SAID_HITS:
                    more = True
                    break
                seen[row["conversation_id"]] = seen.get(row["conversation_id"], 0) + 1
                said.append({"conversation_id": row["conversation_id"], "message_id": row["message_id"], "seq": row["seq"],
                             "at": row["at"], "mine": bool(row["mine"]), "text": excerpt(words, terms),
                             "title": row["title"], "archived": row["archived_at"] is not None})
        for one in named:
            one["archived"] = one.pop("archived_at") is not None
        return {"conversations": named, "said": said, "more": more}
