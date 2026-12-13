"""Read-only investigation tools. None of them can change anything."""

import json
import re
import sqlite3
from typing import Literal

from pydantic import BaseModel, Field

from backend.agents.tools.base import Tool, ToolContext, ToolRejected
from backend.agents.workspace import relative_name, resolve_path

SQL_ROW_LIMIT = 50
LOG_LINE_LIMIT = 200
CODE_LINE_LIMIT = 200
SEARCH_RESULT_LIMIT = 30
FORBIDDEN_SQL = re.compile(
    r"\b(insert|update|delete|drop|alter|create|replace|attach|detach|pragma|vacuum|reindex|analyze)\b",
    re.IGNORECASE)
DOC_TYPES = Literal["policy", "past_bug", "ticket", "prd", "product_doc", "feedback"]


# ------------------------------------------------------------------ read_logs
class ReadLogsArgs(BaseModel):
    file: str = Field(description="log file name, e.g. dialer.log or notifications.log")
    pattern: str | None = Field(None, description="regular expression (case-insensitive) a line must match")
    since: str | None = Field(None, description="only lines at or after this time, e.g. 2026-11-20 or 2026-11-20 10:00")
    until: str | None = Field(None, description="only lines before this time")
    max_lines: int = Field(40, ge=1, le=LOG_LINE_LIMIT, description="how many matching lines to show")


def read_logs(ctx: ToolContext, args: ReadLogsArgs) -> str:
    path = resolve_path(ctx.workspace, f"logs/{args.file}")
    if not path.is_file():
        available = sorted(p.name for p in (ctx.workspace.app_dir / "logs").glob("*.log"))
        raise FileNotFoundError(f"no log '{args.file}'; available: {available}")
    try:
        regex = re.compile(args.pattern, re.IGNORECASE) if args.pattern else None
    except re.error:
        regex = re.compile(re.escape(args.pattern or ""), re.IGNORECASE)
    lines = path.read_text(encoding="utf-8").splitlines()
    matches = [line for line in lines
               if (regex is None or regex.search(line))
               and (args.since is None or line[:len(args.since)] >= args.since)
               and (args.until is None or line[:len(args.until)] < args.until)]
    shown = matches[: args.max_lines]
    header = f"{args.file}: {len(matches)} matching lines out of {len(lines)}"
    more = f"\n... {len(matches) - len(shown)} more matching lines not shown" if len(matches) > len(shown) else ""
    return header + "\n" + "\n".join(shown) + more


# ------------------------------------------------------------------ query_sandbox_db
class QueryArgs(BaseModel):
    sql: str = Field(max_length=2000, description="ONE read-only SELECT (or WITH ... SELECT) statement")


def check_select_only(sql: str) -> str:
    """Return the statement if it is a single SELECT/WITH query, else raise ToolRejected."""
    statement = sql.strip().rstrip(";").strip()
    if ";" in statement:
        raise ToolRejected("sql_rejected", "only ONE statement is allowed (found ';')")
    first_word = statement.split(None, 1)[0].lower() if statement else ""
    if first_word not in ("select", "with"):
        raise ToolRejected("sql_rejected", "only SELECT queries are allowed")
    if FORBIDDEN_SQL.search(statement):
        raise ToolRejected("sql_rejected", "the query contains a write/schema keyword")
    return statement


def query_sandbox_db(ctx: ToolContext, args: QueryArgs) -> str:
    statement = check_select_only(args.sql)
    # Second, independent layer: the connection itself is read-only, so even a query that slipped
    # past the keyword check cannot write.
    uri = ctx.workspace.db_path.resolve().as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=5)
    try:
        connection.execute("PRAGMA query_only = ON")
        cursor = connection.execute(statement)
        columns = [description[0] for description in cursor.description or []]
        rows = cursor.fetchmany(SQL_ROW_LIMIT + 1)
    finally:
        connection.close()
    shown = rows[:SQL_ROW_LIMIT]
    lines = [" | ".join(columns)] + [" | ".join("NULL" if v is None else str(v) for v in row) for row in shown]
    footer = f"({len(shown)} rows)" if len(rows) <= SQL_ROW_LIMIT else f"(first {SQL_ROW_LIMIT} rows shown; more exist)"
    return "\n".join(lines + [footer])


# ------------------------------------------------------------------ search_code / read_code
class SearchCodeArgs(BaseModel):
    pattern: str = Field(description="text or regular expression to find in the app's code, config and policy docs")


def search_code(ctx: ToolContext, args: SearchCodeArgs) -> str:
    try:
        regex = re.compile(args.pattern, re.IGNORECASE)
    except re.error:
        regex = re.compile(re.escape(args.pattern), re.IGNORECASE)
    hits: list[str] = []
    for path in sorted(ctx.workspace.app_dir.rglob("*")):
        if path.suffix not in (".py", ".json", ".md") or "__pycache__" in path.parts:
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if regex.search(line):
                hits.append(f"{relative_name(ctx.workspace, path)}:{number}: {line.strip()}")
    shown = hits[:SEARCH_RESULT_LIMIT]
    more = f"\n... {len(hits) - len(shown)} more matches" if len(hits) > len(shown) else ""
    return (f"{len(hits)} matches\n" + "\n".join(shown) + more) if hits else "no matches"


class ReadCodeArgs(BaseModel):
    path: str = Field(description="file inside sandbox_app/, e.g. sandbox_app/dashboard.py")
    start_line: int = Field(1, ge=1)
    end_line: int | None = Field(None, ge=1, description=f"inclusive; at most {CODE_LINE_LIMIT} lines are shown")


def read_code(ctx: ToolContext, args: ReadCodeArgs) -> str:
    path = resolve_path(ctx.workspace, args.path)
    lines = path.read_text(encoding="utf-8").splitlines()
    end = min(args.end_line or len(lines), len(lines), args.start_line + CODE_LINE_LIMIT - 1)
    numbered = [f"{n:>4} | {lines[n - 1]}" for n in range(args.start_line, end + 1)]
    return f"{relative_name(ctx.workspace, path)} lines {args.start_line}-{end} of {len(lines)}\n" + "\n".join(numbered)


# ------------------------------------------------------------------ read_config
class ReadConfigArgs(BaseModel):
    name: str = Field(description="a section of config.json (dialer, pricing, notifications) or 'all'")


def read_config(ctx: ToolContext, args: ReadConfigArgs) -> str:
    config = json.loads((ctx.workspace.app_dir / "config.json").read_text(encoding="utf-8"))
    if args.name in ("all", "config.json"):
        return json.dumps(config, indent=2)
    if args.name not in config:
        raise KeyError(f"no config section '{args.name}'; sections: {sorted(config)}")
    return json.dumps({args.name: config[args.name]}, indent=2)


# ------------------------------------------------------------------ search_knowledge
class SearchKnowledgeArgs(BaseModel):
    query: str
    doc_types: list[DOC_TYPES] | None = Field(None, description="limit to these document types")
    k: int = Field(3, ge=1, le=6)


def search_knowledge(ctx: ToolContext, args: SearchKnowledgeArgs) -> str:
    if ctx.knowledge is None:
        raise RuntimeError("no knowledge base configured")
    types = tuple(args.doc_types) if args.doc_types else None
    results = ctx.knowledge.retriever.search(args.query, args.k, as_of=ctx.as_of, doc_types=types)
    if not results:
        return "no documents found"
    blocks = []
    for r in results:
        meta = [r.doc.id, r.doc.doc_type, f"status {r.doc.status}"]
        if r.doc.effective_date:
            meta.append(f"effective from {r.doc.effective_date}")
        if r.conflict:
            meta.append(f"CONFLICTS WITH {', '.join(r.conflicts_with)}")
        blocks.append(f"[doc:{r.doc.doc_key}] {r.doc.title} ({'; '.join(meta)})\n{r.doc.body[:700]}")
    return f"as of {ctx.as_of}:\n" + "\n\n".join(blocks)


INVESTIGATION_TOOLS: list[Tool] = [
    Tool("read_logs", "Read lines from an application log, filtered by regex and time range.", ReadLogsArgs, read_logs),
    Tool("query_sandbox_db", f"Run ONE read-only SELECT on the app database (max {SQL_ROW_LIMIT} rows). "
         "Tables: agents, customers, loans, transactions(id, loan_id, agent_id, amount, status, created_at), "
         "call_attempts.", QueryArgs, query_sandbox_db),
    Tool("search_code", "Find text in the app's code, config.json and policy docs (file:line: text).",
         SearchCodeArgs, search_code),
    Tool("read_code", "Read a file of the app with line numbers.", ReadCodeArgs, read_code),
    Tool("read_config", "Read a section of the app's config.json.", ReadConfigArgs, read_config),
    Tool("search_knowledge", "Search company knowledge: policies (versioned by date), past bugs, tickets, "
         "PRDs, product docs, feedback. Cite results as [doc:KEY].", SearchKnowledgeArgs, search_knowledge),
]
