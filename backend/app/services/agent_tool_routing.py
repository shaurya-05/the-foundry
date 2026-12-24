"""Which tools a turn offers the planner, decided from the message itself.

A small local planner offered every tool on every turn picks wrong ones (it created a watch when asked what
a watch had found) and spends prompt on definitions it cannot use. Offering only what the message could
need is cheaper and more accurate. Miss-safe: nothing here performs anything.
"""
import re

_LEAD = r"^\s*(?:(?:ok(?:ay)?|yes|yeah|hey|h3ro|please|can you|could you|would you|will you|let'?s|go ahead and|and|also|now)[,\s]+)*"
_VERBS = (r"add|create|make|put|remind|mark|tick|cross|complete|finish|close|move|reschedule|postpone|push|"
          r"change|set|update|unblock|block|rename|bump|raise|lower")
_TASK_PHRASES = (r"\b(add (?:a |another )?(?:new )?task|remind me to|mark .{1,60}?(?:as )?(?:done|complete|completed|blocked|in progress)|"
                 r"(?:mark|tick|cross|update|change|move|set|push|close|bump) (?:it|that|this|them)\b|"
                 r"i(?:'ve| have)? (?:just )?(?:finished|completed|sent|shipped))\b")
_ACTION = re.compile(_LEAD + rf"({_VERBS}|remember|note|save|watch|keep|stop|cancel)\b|" + _TASK_PHRASES, re.I)
_TASKS = re.compile(_LEAD + rf"({_VERBS})\b|" + _TASK_PHRASES, re.I)
# "Should I mark it done?" asks for an opinion. "Can you mark it done?" asks for the change.
_ASKING = re.compile(r"^\s*(should|shall|would it|is it|is there|are|am|do|does|did|have|has|why|what|when|where|who|how|which)\b", re.I)
_WATCH = re.compile(r"\b(watch(?:es|ing)?|monitor\w*|keep (?:an )?eye|track\w*|alert|notify)\b", re.I)
_REMEMBER = re.compile(r"\b(remember|note that|from now on|for future|don'?t forget|save (?:this|that))\b", re.I)
_QUESTION = re.compile(r"\?\s*$|^\s*(what|when|where|who|why|how|which|is|are|am|do|does|did|have|has|can|could|should|would)\b", re.I)
_FILES = re.compile(r"\b(files?|folder|director(?:y|ies)|documents?|pdf|csv|spreadsheet|upload\w*|attach\w*|readme)\b|\w\.(?:md|txt|pdf|csv|json|docx?|xlsx?|py|ts)\b", re.I)
_SYSTEM = re.compile(r"\b(open|launch|lock|go to|browse to|pull up)\b|https?://", re.I)
_CLAIM = re.compile(
    r"\bi(?:'ve| have)? (?:now )?(?:added|created|marked|updated|moved|saved|rescheduled|changed|deleted|sent)\b"
    r"|\b(?:has|have) been (?:added|created|marked|updated|moved|saved|rescheduled|changed|deleted|sent)\b"
    r"|\b(?:is|are) (?:now )?(?:marked|moved|rescheduled|updated|added)\b"
    r"|^\s*(?:done\b|added|updated|marked|moved|saved|updating|adding|marking|moving|i'?ll (?:add|mark|move|update))", re.I)


def is_plain_question(message: str) -> bool:
    """A question wants an answer about what exists. "Can you put together ..." is a request, not this."""
    return bool(_ASKING.search(message or ""))


def is_action_request(message: str) -> bool:
    return bool(_ACTION.search(message or "")) and not _ASKING.search(message or "")


_TASK_WORDS = re.compile(r"\b(tasks?|to-?dos?|remind|done|complete[d]?|due|blocked|priority|in progress)\b", re.I)


def is_task_request(message: str) -> bool:
    """An instruction about a task, as opposed to "create me a pitch outline" (which is a build goal)."""
    return bool(_TASKS.search(message or "") and _TASK_WORDS.search(message or "") and not _ASKING.search(message or ""))


def claims_a_change(answer: str) -> bool:
    return bool(_CLAIM.search((answer or "").replace("’", "'")))


def select_tool_definitions(definitions: list[dict], message: str, previous: str = "", *, web: bool = True) -> list[dict]:
    """`previous` is the founder's last message, so "yes, do it" keeps the tools the ask needed."""
    text = message or ""
    both = f"{previous or ''}\n{text}"
    follow_up = len(text.split()) <= 6
    scope = both if follow_up else text

    def wanted(name: str) -> bool:
        if name in ("memory_read", "daily_brief"):
            return False  # both are consulted by the loop itself, before the model is asked anything
        if name in ("task_create", "task_update"):
            if _ASKING.search(text):
                return False
            return bool(_TASKS.search(text) or (follow_up and _TASKS.search(previous or "")))
        if name in ("create_watch", "list_watches", "cancel_watch"):
            return bool(_WATCH.search(scope))
        if name == "memory_write":
            return bool(_REMEMBER.search(text) or (not _QUESTION.search(text) and not _TASKS.search(text)
                                                   and not _WATCH.search(text)))
        if name in ("list_files", "read_file", "system_file_list", "system_file_read"):
            return bool(_FILES.search(scope))
        if name == "system_action":
            return bool(_SYSTEM.search(scope))
        if name == "web_search":
            return web
        return True

    return [d for d in definitions if wanted(d.get("function", {}).get("name", ""))]


_RECORDS_QUESTION = re.compile(
    r"^\s*(what|which|how many|show|list)\b.*\b(overdue|late|blocked|stuck|due|in progress|high.priority|open tasks?)\b", re.I)
_REFERS_BACK = re.compile(r"\b(it|its|that|those|them|they|this one|these|one|ones|also|else|instead|again|and)\b", re.I)


def is_records_question(message: str) -> bool:
    """"What is overdue?": answerable from the workspace alone, with no word pointing at an earlier turn."""
    return bool(_RECORDS_QUESTION.search(message or "")) and not _REFERS_BACK.search(message or "")

