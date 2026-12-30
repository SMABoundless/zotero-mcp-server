# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "mcp[cli]>=1.30.0,<3",
#   "pyzotero",
# ]
# ///
"""
Zotero MCP Server — Full Read/Write Access
Connects Claude to your Zotero library via the Model Context Protocol.
"""

import asyncio
import json
import os
from mcp.server import Server, NotificationOptions
from mcp.server.models import InitializationOptions
import mcp.server.stdio
import mcp.types as types
from pyzotero import zotero

# ── Credentials ──────────────────────────────────────────────────────────────
ZOTERO_API_KEY    = os.environ.get("ZOTERO_API_KEY", "")
ZOTERO_USER_ID    = os.environ.get("ZOTERO_USER_ID", "")
ZOTERO_LIB_TYPE   = os.environ.get("ZOTERO_LIB_TYPE", "user")

# ── Client ───────────────────────────────────────────────────────────────────
zot = zotero.Zotero(ZOTERO_USER_ID, ZOTERO_LIB_TYPE, ZOTERO_API_KEY)


# ── Helpers ───────────────────────────────────────────────────────────────────
def _fmt(item: dict) -> str:
    """Return a concise, readable summary of a Zotero item."""
    d = item.get("data", {})
    title   = d.get("title", "No title")
    authors = ", ".join(
        f"{c.get('lastName','')}, {c.get('firstName','')}"
        for c in d.get("creators", [])
        if c.get("creatorType") == "author"
    )
    year    = (d.get("date") or "")[:4]
    journal = d.get("publicationTitle", "")
    doi     = d.get("DOI", "")
    key     = item.get("key", "")
    lines   = [f"[{key}] {title}"]
    if authors: lines.append(f"  Authors : {authors}")
    if journal: lines.append(f"  Journal : {journal}")
    if year:    lines.append(f"  Year    : {year}")
    if doi:     lines.append(f"  DOI     : {doi}")
    return "\n".join(lines)


def _build_template(meta: dict) -> dict:
    """Convert flat article metadata dict → Zotero journalArticle template."""
    t = zot.item_template("journalArticle")
    t["title"] = meta.get("title", "")

    authors = meta.get("authors", [])
    if authors:
        t["creators"] = [
            {
                "creatorType": "author",
                "firstName": a.get("firstName", ""),
                "lastName":  a.get("lastName",  ""),
            }
            for a in authors if isinstance(a, dict)
        ]

    if meta.get("journal"):   t["publicationTitle"] = meta["journal"]
    if meta.get("year"):      t["date"]             = str(meta["year"])
    if meta.get("doi"):       t["DOI"]              = meta["doi"]
    if meta.get("abstract"):  t["abstractNote"]     = meta["abstract"]
    if meta.get("volume"):    t["volume"]           = str(meta["volume"])
    if meta.get("issue"):     t["issue"]            = str(meta["issue"])
    if meta.get("pages"):     t["pages"]            = meta["pages"]
    if meta.get("url"):       t["url"]              = meta["url"]

    extras = []
    if meta.get("pmid"):  extras.append(f"PMID: {meta['pmid']}")
    if meta.get("issn"):  extras.append(f"ISSN: {meta['issn']}")
    if extras:            t["extra"] = "\n".join(extras)

    return t


# ── Failures ──────────────────────────────────────────────────────────────────
BATCH_SIZE = 50  # Zotero takes at most 50 new items per request


def _is_a(exc: BaseException, *names: str) -> bool:
    """True if the exception is of one of these classes, by name.

    pyzotero's HTTP library is httpx in some releases and httpx2 in others,
    with the same class names, so the names are compared and not the classes.
    """
    return any(c.__name__ in names for c in type(exc).__mro__)


def _reason_given(response) -> str:
    """Zotero's own short explanation, or "" if it sent none (or a web page)."""
    text = response.text.strip()
    if not text or len(text) > 300 or text.startswith("<"):
        return ""
    return text.rstrip(".")


def _failure(exc: Exception) -> tuple[str, bool]:
    """Explain a failed request, and say whether Zotero may have acted on it.

    A request that Zotero refused, or that never reached it, saved nothing.
    When the answer was lost or unreadable, there is no way to tell.
    pyzotero's own message is not passed on: it includes the request's address,
    which holds the user ID.
    """
    response = getattr(exc.__cause__, "response", None)  # set by pyzotero
    if response is not None:
        status = response.status_code
        if status >= 500:
            return f"Zotero had a problem of its own (HTTP {status}). Try again shortly.", True
        given = _reason_given(response)
        reason = f"Zotero refused the request (HTTP {status}{': ' + given if given else ''})."
        if status in (401, 403):
            reason += " Check ZOTERO_API_KEY and ZOTERO_USER_ID, and that the key has access to this library."
        elif status == 404:
            reason = "Zotero has nothing with that key in this library (HTTP 404)."
        return reason, False

    last = getattr(zot, "request", None)
    rate_limited = getattr(last, "status_code", None) == 429
    if _is_a(exc, "TooManyRetriesError", "TooManyRequestsError") or (
        # pyzotero reads a rate-limit answer to a new item as if it were JSON
        rate_limited and _is_a(exc, "JSONDecodeError")
    ):
        return "Zotero is limiting how fast requests can be made. Try again in a few minutes.", False
    if _is_a(exc, "JSONDecodeError"):
        return "Zotero sent an answer that could not be read. Try again shortly.", True
    if _is_a(exc, "ConnectError", "ConnectTimeout", "PoolTimeout"):
        return "Could not connect to Zotero. Check the network connection.", False
    if _is_a(exc, "TimeoutException"):
        return "Zotero did not answer in time. Try again shortly.", True
    if _is_a(exc, "TransportError"):
        return "The connection to Zotero was lost before it answered.", True
    # Anything else from pyzotero was raised before it sent a request
    return f"Error: {exc or type(exc).__name__}", not _is_a(exc, "PyZoteroError")


def _refused(resp: dict) -> dict[int, str]:
    """The entries Zotero refused in a write it accepted: position → reason."""
    return {
        int(i): (f or {}).get("message") or "no reason given"
        for i, f in ((resp or {}).get("failed") or {}).items()
    }


def _span(first: int, last: int) -> str:
    return f"Article {first}" if first == last else f"Articles {first} to {last}"


def _add_batches(articles: list[dict], templates: list[dict], col_key: str | None) -> str:
    """Create the items 50 at a time and report exactly what became of them.

    A retry of articles that were already saved would duplicate them, so when a
    batch fails, the report says which articles are saved and which are not.
    """
    total = len(templates)
    n_added = 0
    refused: dict[int, str] = {}
    stopped = None  # (reason, may have been saved, first and last article of the batch)
    for start in range(0, total, BATCH_SIZE):
        batch = templates[start : start + BATCH_SIZE]
        try:
            resp = zot.create_items(batch)
        except Exception as exc:
            stopped = (*_failure(exc), start + 1, start + len(batch))
            break
        n_added += len((resp or {}).get("successful") or {})
        refused.update({start + i: why for i, why in _refused(resp).items()})

    if stopped:
        reason, may_be_saved, first, last = stopped
        lines = [f"Added {n_added} of {total} article(s) to Zotero, then stopped. {reason}"]
        if first > 1:
            but = ", except those refused below" if refused else ""
            lines.append(f"{_span(1, first - 1)}: saved{but}. Do not send these again, or they will be duplicated.")
        if may_be_saved:
            lines.append(
                f"{_span(first, last)}: may or may not have been saved. "
                "Check with get_recent_items before sending these again."
            )
            if last < total:
                lines.append(f"{_span(last + 1, total)}: not saved.")
        else:
            lines.append(f"{_span(first, total)}: not saved.")
    else:
        preview = "; ".join(a.get("title", "?") for a in articles[:4])
        if total > 4:
            preview += f" … and {total - 4} more"
        mark = "" if refused else "✓ "
        lines = [f"{mark}Added {n_added} of {total} article(s) to Zotero.", preview]
    if refused:
        lines.append(f"Zotero refused {len(refused)}:")
        lines.extend(
            f"  {i + 1}. {articles[i].get('title', '?')}: {why}" for i, why in sorted(refused.items())
        )
    if col_key and n_added:
        lines.append(f"Saved to collection: {col_key}")
    return "\n  ".join(lines)


# ── Tool definitions ──────────────────────────────────────────────────────────
async def list_tools() -> list[types.Tool]:
    return [
        # ── READ ──────────────────────────────────────────────────────────────
        types.Tool(
            name="search_library",
            description=(
                "Search your Zotero library by any keyword, title, author, or phrase. "
                "Returns matching items with key metadata."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search terms"},
                    "limit": {"type": "integer", "default": 25, "description": "Max results to return"},
                },
                "required": ["query"],
            },
        ),
        types.Tool(
            name="get_collections",
            description="List all collections (folders) in your Zotero library, with their keys and item counts.",
            inputSchema={"type": "object", "properties": {}},
        ),
        types.Tool(
            name="get_collection_items",
            description="Get all items inside a specific Zotero collection.",
            inputSchema={
                "type": "object",
                "properties": {
                    "collection_key": {"type": "string", "description": "The collection key (from get_collections)"},
                    "limit": {"type": "integer", "default": 50},
                },
                "required": ["collection_key"],
            },
        ),
        types.Tool(
            name="get_item_details",
            description="Get the full metadata record for a specific Zotero item by its key.",
            inputSchema={
                "type": "object",
                "properties": {
                    "item_key": {"type": "string", "description": "The item key (e.g. from search results)"},
                },
                "required": ["item_key"],
            },
        ),
        types.Tool(
            name="get_recent_items",
            description="Get the most recently added items in your Zotero library.",
            inputSchema={
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "default": 10, "description": "Number of recent items to return"},
                },
            },
        ),

        # ── WRITE ─────────────────────────────────────────────────────────────
        types.Tool(
            name="add_article",
            description=(
                "Add a single journal article to your Zotero library. "
                "Use this after finding a paper via PubMed, Scopus, CrossRef, or ERIC."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "title":          {"type": "string"},
                    "authors":        {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "firstName": {"type": "string"},
                                "lastName":  {"type": "string"},
                            },
                        },
                        "description": "List of {firstName, lastName} objects",
                    },
                    "journal":        {"type": "string"},
                    "year":           {"type": "string"},
                    "doi":            {"type": "string"},
                    "abstract":       {"type": "string"},
                    "volume":         {"type": "string"},
                    "issue":          {"type": "string"},
                    "pages":          {"type": "string"},
                    "url":            {"type": "string"},
                    "pmid":           {"type": "string"},
                    "issn":           {"type": "string"},
                    "collection_key": {"type": "string", "description": "Optional: save directly into this collection"},
                },
                "required": ["title"],
            },
        ),
        types.Tool(
            name="add_multiple_articles",
            description=(
                "Add a batch of journal articles to Zotero at once. "
                "Ideal for saving a set of search results in one step."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "articles": {
                        "type": "array",
                        "description": "List of article metadata objects (same fields as add_article)",
                        "items": {
                            "type": "object",
                            "properties": {
                                "title":    {"type": "string"},
                                "authors":  {"type": "array", "items": {"type": "object"}},
                                "journal":  {"type": "string"},
                                "year":     {"type": "string"},
                                "doi":      {"type": "string"},
                                "abstract": {"type": "string"},
                                "volume":   {"type": "string"},
                                "issue":    {"type": "string"},
                                "pages":    {"type": "string"},
                                "url":      {"type": "string"},
                                "pmid":     {"type": "string"},
                                "issn":     {"type": "string"},
                            },
                            "required": ["title"],
                        },
                    },
                    "collection_key": {
                        "type": "string",
                        "description": "Optional: save all articles into this collection",
                    },
                },
                "required": ["articles"],
            },
        ),
        types.Tool(
            name="create_collection",
            description="Create a new collection (folder) in your Zotero library.",
            inputSchema={
                "type": "object",
                "properties": {
                    "name":       {"type": "string", "description": "Name for the new collection"},
                    "parent_key": {"type": "string", "description": "Optional: key of a parent collection (for sub-folders)"},
                },
                "required": ["name"],
            },
        ),
        types.Tool(
            name="add_item_to_collection",
            description="Add an existing Zotero item to a collection.",
            inputSchema={
                "type": "object",
                "properties": {
                    "item_key":       {"type": "string"},
                    "collection_key": {"type": "string"},
                },
                "required": ["item_key", "collection_key"],
            },
        ),
    ]


# ── Tool execution ────────────────────────────────────────────────────────────
async def call_tool(name: str, arguments: dict) -> list[types.TextContent]:
    def txt(s: str) -> list[types.TextContent]:
        return [types.TextContent(type="text", text=s)]

    creating = None  # what a create request was for, once it has been sent
    try:
        # ── READ ──────────────────────────────────────────────────────────────
        if name == "search_library":
            items = zot.items(q=arguments["query"], limit=arguments.get("limit", 25))
            if not items:
                return txt(f"No results found for: {arguments['query']}")
            return txt(f"Found {len(items)} item(s):\n\n" + "\n\n".join(_fmt(i) for i in items))

        elif name == "get_collections":
            cols = zot.collections()
            if not cols:
                return txt("Your library has no collections yet.")
            lines = [
                f"[{c['key']}] {c['data'].get('name','?')}  ({c['data'].get('numItems', 0)} items)"
                for c in cols
            ]
            return txt("Your Zotero collections:\n\n" + "\n".join(lines))

        elif name == "get_collection_items":
            items = zot.collection_items(arguments["collection_key"], limit=arguments.get("limit", 50))
            if not items:
                return txt("No items found in this collection.")
            return txt(f"{len(items)} item(s):\n\n" + "\n\n".join(_fmt(i) for i in items))

        elif name == "get_item_details":
            item = zot.item(arguments["item_key"])
            return txt(json.dumps(item.get("data", {}), indent=2))

        elif name == "get_recent_items":
            items = zot.items(limit=arguments.get("limit", 10), sort="dateAdded", direction="desc")
            if not items:
                return txt("No items found.")
            return txt(f"Most recent {len(items)} item(s):\n\n" + "\n\n".join(_fmt(i) for i in items))

        # ── WRITE ─────────────────────────────────────────────────────────────
        elif name == "add_article":
            col_key  = arguments.pop("collection_key", None)
            template = _build_template(arguments)
            if col_key:
                template["collections"] = [col_key]
            creating = "article"
            resp = zot.create_items([template])
            if resp and resp.get("successful"):
                key = list(resp["successful"].values())[0].get("key", "?")
                return txt(f"✓ Added to Zotero: \"{arguments.get('title','')}\"\n  Item key: {key}")
            return txt(f"Zotero did not add this article: {_refused(resp).get(0, 'no reason given')}")

        elif name == "add_multiple_articles":
            articles  = arguments["articles"]
            col_key   = arguments.get("collection_key")
            templates = []
            for a in articles:
                t = _build_template(a)
                if col_key:
                    t["collections"] = [col_key]
                templates.append(t)

            return txt(_add_batches(articles, templates, col_key))

        elif name == "create_collection":
            data = {"name": arguments["name"]}
            if arguments.get("parent_key"):
                data["parentCollection"] = arguments["parent_key"]
            creating = "collection"
            resp = zot.create_collections([data])
            if resp and resp.get("successful"):
                key = list(resp["successful"].values())[0].get("key", "?")
                return txt(f"✓ Collection \"{arguments['name']}\" created.\n  Collection key: {key}")
            return txt(f"Zotero did not create this collection: {_refused(resp).get(0, 'no reason given')}")

        elif name == "add_item_to_collection":
            item = zot.item(arguments["item_key"])
            d    = item["data"]
            cols = d.get("collections", [])
            if arguments["collection_key"] not in cols:
                cols.append(arguments["collection_key"])
                d["collections"] = cols
                zot.update_item(item)
            return txt(f"✓ Item {arguments['item_key']} added to collection {arguments['collection_key']}")

        return txt(f"Unknown tool: {name}")

    except Exception as exc:
        reason, may_be_saved = _failure(exc)
        if creating and may_be_saved:
            check = "get_recent_items" if creating == "article" else "get_collections"
            reason += (
                f" The {creating} may or may not have been saved: "
                f"check with {check} before trying again."
            )
        elif creating or name in ("add_article", "add_multiple_articles"):
            # Before the create request, only a blank form has been fetched
            reason += " Nothing was saved."
        return txt(reason)


# ── Server ────────────────────────────────────────────────────────────────────
if hasattr(Server, "list_tools"):
    # mcp 1.x registers handlers with decorators
    server = Server("zotero-rw")
    server.list_tools()(list_tools)
    server.call_tool()(call_tool)
else:
    # mcp 2.x takes handlers in the constructor; each receives (ctx, params)
    async def _on_list_tools(ctx, params) -> types.ListToolsResult:
        return types.ListToolsResult(tools=await list_tools())

    async def _on_call_tool(ctx, params) -> types.CallToolResult:
        return types.CallToolResult(content=await call_tool(params.name, params.arguments or {}))

    server = Server("zotero-rw", on_list_tools=_on_list_tools, on_call_tool=_on_call_tool)


# ── Entry point ───────────────────────────────────────────────────────────────
async def main():
    async with mcp.server.stdio.stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            InitializationOptions(
                server_name="zotero-rw",
                server_version="1.0.0",
                capabilities=server.get_capabilities(
                    notification_options=NotificationOptions(),
                    experimental_capabilities={},
                ),
            ),
        )


if __name__ == "__main__":
    asyncio.run(main())
