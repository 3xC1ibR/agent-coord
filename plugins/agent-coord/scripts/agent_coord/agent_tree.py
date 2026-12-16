"""Read-only agent and fork families, independent of filters and placement."""
from collections import defaultdict
import json

from .inventory_projection import list_card
from .store import CoordinationError
from .workspaces import matches_any_workspace

TREE_CARD_SUMMARY_CHARACTERS = 320


def tree_card(thread: dict) -> dict:
    """Project a family card with bounded summaries and no execution/history blobs."""
    card = list_card(thread)
    for key in ("checkpoints", "checkpoint_count", "checkpoints_deferred", "usage", "children", "close_when_done",
                "execution", "completion_summary", "orchestration_workspaces"):
        card.pop(key, None)
    checkpoint = card.get("checkpoint")
    has_checkpoint_summary = False
    if isinstance(checkpoint, dict):
        summary = checkpoint.get("summary")
        next_action = checkpoint.get("next_action")
        has_checkpoint_summary = bool(isinstance(summary, str) and summary.strip())
        if (isinstance(summary, str) and len(summary) > TREE_CARD_SUMMARY_CHARACTERS) or (
            isinstance(next_action, str) and len(next_action) > TREE_CARD_SUMMARY_CHARACTERS
        ):
            checkpoint = dict(checkpoint)
            if isinstance(summary, str) and len(summary) > TREE_CARD_SUMMARY_CHARACTERS:
                checkpoint["summary"] = summary[:TREE_CARD_SUMMARY_CHARACTERS]
            if isinstance(next_action, str) and len(next_action) > TREE_CARD_SUMMARY_CHARACTERS:
                checkpoint["next_action"] = next_action[:TREE_CARD_SUMMARY_CHARACTERS]
            card["checkpoint"] = checkpoint
    request = card.get("original_request")
    if isinstance(request, str):
        if card.get("attention") == "archived" and has_checkpoint_summary:
            card["original_request"] = ""
        elif len(request) > TREE_CARD_SUMMARY_CHARACTERS:
            card["original_request"] = request[:TREE_CARD_SUMMARY_CHARACTERS]
            card["original_request_truncated"] = True
    if card.get("attention") == "archived":
        card["last_tool"] = None
    return card


def _break_cycles(parents: dict[str, str]) -> dict[str, str]:
    cleaned = dict(parents)
    for child in sorted(cleaned):
        seen, parent = {child}, cleaned.get(child)
        while parent and parent not in seen:
            seen.add(parent)
            parent = cleaned.get(parent)
        if parent:
            cleaned.pop(child, None)
    return cleaned


def agent_tree(sessions, thread_id, *, include_closed=True, creators=None, parents=None, relations=None,
               selected=None):
    """Project an agent/fork family in one batched SQLite snapshot.

    ``selected`` is the already projected record of ``thread_id``; its card is
    taken from it so that opening a conversation projects the thread once.
    """
    # This must not resume a provider, mark messages read, or recover usage logs.
    if creators is None or parents is None or relations is None:
        family = sessions.family_snapshot()
        creators = family.creators if creators is None else creators
        parents = family.parents if parents is None else parents
        relations = family.relations if relations is None else relations
    with sessions.store.reading(), sessions.store._connection() as db:
        db.execute("BEGIN")
        acyclic_parents = _break_cycles(parents)
        children = defaultdict(list)
        for child, parent in acyclic_parents.items():
            children[parent].append(child)

        candidate_root = thread_id
        while acyclic_parents.get(candidate_root):
            candidate_root = acyclic_parents[candidate_root]
        component_ids = []
        stack = [candidate_root]
        seen_component = set()
        while stack:
            current = stack.pop()
            if current in seen_component:
                continue
            seen_component.add(current)
            component_ids.append(current)
            stack.extend(children.get(current, ()))

        tables = {row[0] for row in db.execute("""SELECT name FROM sqlite_master
            WHERE type='table' AND name IN ('thread_organization', 'native_subagents')""")}
        packed_component = json.dumps(component_ids)
        # Each component member only needs its own index membership, in the
        # same snapshot as its browser and organization membership.
        native = ("EXISTS(SELECT 1 FROM native_subagents n WHERE n.thread_id = t.thread_id)"
                  if "native_subagents" in tables else "0")
        if "thread_organization" in tables:
            meta_rows = db.execute(
                f"""SELECT t.thread_id, t.attention, s.cwd, {native} AS is_native,
                          EXISTS(SELECT 1 FROM browser_sessions b WHERE b.thread_id = t.thread_id) AS is_browser,
                          p.id AS group_id, p.cwd AS group_cwd
                   FROM work_threads t
                   JOIN sessions s ON s.session_id = t.thread_id
                   LEFT JOIN thread_organization o ON o.thread_id = t.thread_id
                   LEFT JOIN named_projects p ON p.id = o.project_id
                   WHERE t.thread_id IN (SELECT value FROM json_each(?))""",
                (packed_component,),
            ).fetchall()
        else:
            meta_rows = db.execute(
                f"""SELECT t.thread_id, t.attention, s.cwd, {native} AS is_native,
                          EXISTS(SELECT 1 FROM browser_sessions b WHERE b.thread_id = t.thread_id) AS is_browser,
                          NULL AS group_id, NULL AS group_cwd
                   FROM work_threads t
                   JOIN sessions s ON s.session_id = t.thread_id
                   WHERE t.thread_id IN (SELECT value FROM json_each(?))""",
                (packed_component,),
            ).fetchall()

    extras = tuple(getattr(sessions, "extra_workspaces", ()))
    workspace_cache: dict[str, bool] = {}

    def _allowed_cwd(directory: str) -> bool:
        if sessions.cwd is None:
            return True
        cached = workspace_cache.get(directory)
        if cached is None:
            cached = matches_any_workspace(directory, sessions.cwd, extras)
            workspace_cache[directory] = cached
        return cached

    accessible_meta = {}
    for row in meta_rows:
        allowed = _allowed_cwd(row["cwd"]) or (
            row["group_id"] is not None and (row["group_cwd"] is None or _allowed_cwd(row["group_cwd"]))
        )
        if allowed:
            # A closed provider subagent can be shown again, as a closed app agent can.
            accessible_meta[row["thread_id"]] = (row["attention"], bool(row["is_browser"] or row["is_native"]))

    if thread_id not in accessible_meta:
        raise CoordinationError("Work thread not found in this workspace.")

    root = thread_id
    while acyclic_parents.get(root) in accessible_meta:
        root = acyclic_parents[root]
    visible_ids = []
    visible_set = set()
    pending = [root]
    while pending:
        identifier = pending.pop()
        if identifier in visible_set or identifier not in accessible_meta:
            continue
        visible_set.add(identifier)
        visible_ids.append(identifier)
        pending.extend(children.get(identifier, ()))

    closed_browser_count = sum(
        1
        for identifier in visible_ids
        if identifier != root
        and accessible_meta[identifier][0] == "archived"
        and accessible_meta[identifier][1]
    )

    if include_closed:
        retained_ids = visible_ids
    else:
        retained_set = {root, thread_id}
        for identifier in visible_ids:
            if accessible_meta[identifier][0] != "archived" or identifier == thread_id:
                cursor = identifier
                while cursor and cursor in visible_set:
                    retained_set.add(cursor)
                    if cursor == root:
                        break
                    cursor = acyclic_parents.get(cursor)
        retained_ids = [identifier for identifier in visible_ids if identifier in retained_set]

    projected_ids = [identifier for identifier in retained_ids
                     if selected is None or identifier != selected["thread_id"]]
    records = sessions.work_threads_by_ids(projected_ids, cards_only=True, _creators=creators, _relations=relations)
    if selected is not None and selected["thread_id"] in retained_ids:
        records[selected["thread_id"]] = selected
    retained_visible = set(records)
    data = []
    for identifier in retained_ids:
        record = records.get(identifier)
        if record is None:
            continue
        parent = acyclic_parents.get(identifier)
        while parent and parent not in retained_visible:
            parent = acyclic_parents.get(parent) if parent in visible_set else None
        card = tree_card(record)
        card["agent_parent_id"] = parent if parent in retained_visible else None
        data.append(card)
    data.sort(key=lambda t: (t["created_at"], t["thread_id"]))
    result = {"root_thread_id": root, "data": data}
    if not include_closed and len(retained_ids) < len(visible_ids):
        result["partial_closed"] = True
        result["closed_browser_count"] = closed_browser_count
    return result


def family_parents(db, creators, overrides):
    parents = {child: creator["thread_id"] for child, creator in creators.items()
               if creator["mode"] == "orchestration"}
    for row in db.execute("""SELECT parent_session_id, child_session_id FROM delegations
                             WHERE child_session_id IS NOT NULL ORDER BY created_at, delegation_id"""):
        parents.setdefault(row[1], row[0])
    # A provider-native subagent stands under the thread that spawned it.
    from .native_subagent_index import parents as native_parents
    for child, parent in native_parents(db).items():
        parents.setdefault(child, parent)
    # An explicit supervision transfer replaces the creator edge.
    parents.update(overrides)
    # Fork lineage is a display relationship, not supervision ownership.
    for row in db.execute("""SELECT thread_id, forked_from_thread_id FROM work_threads
                             WHERE forked_from_thread_id IS NOT NULL"""):
        parents.setdefault(row[0], row[1])
    return parents


def project_family(selected, parents, read_thread):
    """Follow only visible ancestors and descendants; an inaccessible intermediate ends the branch."""
    thread_id = selected["thread_id"]
    # Old data can contain cycles. The same edge is dropped for every entry point.
    for child in sorted(parents):
        seen, parent = {child}, parents.get(child)
        while parent and parent not in seen:
            seen.add(parent)
            parent = parents.get(parent)
        if parent:
            parents.pop(child, None)
    children = defaultdict(list)
    for child, parent in parents.items():
        children[parent].append(child)
    records = {thread_id: selected}

    def read(identifier):
        if identifier not in records:
            try:
                records[identifier] = read_thread(identifier)
            except CoordinationError:
                return None  # Missing or outside this runtime's workspace.
        return records[identifier]

    root = thread_id
    while parents.get(root) and read(parents[root]) is not None:
        root = parents[root]
    pending, visible = [root], {}
    while pending:
        identifier = pending.pop()
        if identifier in visible:
            continue
        record = read(identifier)
        if record is None:
            continue
        visible[identifier] = record
        pending.extend(children[identifier])
    data = [{**record, "agent_parent_id": parents.get(identifier) if parents.get(identifier) in visible else None}
            for identifier, record in visible.items()]
    data.sort(key=lambda t: (t["created_at"], t["thread_id"]))
    return {"root_thread_id": root, "data": data}
