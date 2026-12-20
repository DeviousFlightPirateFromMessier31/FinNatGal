import json
from pathlib import Path
from typing import Any
from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.containers import Horizontal
from textual.widgets import Header, Footer, Input, ListView, ListItem, Label, Tree, Static
from textual.widgets.tree import TreeNode

MAX_LIST_RESULTS = 500


def is_empty(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}


def has_content(data: Any) -> bool:
    if is_empty(data):
        return False
    if isinstance(data, dict):
        return any(has_content(v) for v in data.values())
    if isinstance(data, list):
        return any(has_content(item) for item in data)
    return True


def record_matches(data: Any, key_query: str, val_query: str | None) -> bool:
    """Recursively checks if a record has a non-empty matching key (and optional value)."""
    if isinstance(data, dict):
        for k, v in data.items():
            if not has_content(v):
                continue
            if key_query in k.lower():
                if val_query is None or value_matches(v, val_query):
                    return True
            if isinstance(v, (dict, list)) and record_matches(v, key_query, val_query):
                return True
    elif isinstance(data, list):
        for item in data:
            if record_matches(item, key_query, val_query):
                return True
    return False


def value_matches(data: Any, val_query: str) -> bool:
    if isinstance(data, dict):
        return any(value_matches(v, val_query) for v in data.values())
    if isinstance(data, list):
        return any(value_matches(item, val_query) for item in data)
    return val_query in str(data).lower()


def get_record_summary(record: dict, index: int) -> str:
    obj_id = record.get("objectId", index)
    title = record.get("title", {})
    name = ""
    if isinstance(title, dict):
        name = title.get("en") or title.get("fi") or title.get("sv") or ""
    if not name:
        name = record.get("inventoryNumber", "Untitled")
    return f"#{obj_id} — {name}"


def build_record_tree(node: TreeNode, data: Any, parent_key: str = "") -> None:
    """Populates the Tree and stores (filter_key, value) tuples on selectable leaf nodes."""
    if isinstance(data, dict):
        for key, value in data.items():
            if not has_content(value):
                continue
            if isinstance(value, (dict, list)):
                label = Text.assemble((str(key), "bold cyan"), (f" ({len(value)})", "dim"))
                branch = node.add(label, data=None)
                build_record_tree(branch, value, parent_key=str(key))
            else:
                label = Text.assemble((f"{key}: ", "bold green"), (repr(value), "white"))
                # Store (key, value) tuple so selecting this leaf can filter by it
                node.add_leaf(label, data=(str(key), value))

    elif isinstance(data, list):
        for idx, item in enumerate(data):
            if not has_content(item):
                continue
            if isinstance(item, (dict, list)):
                label = Text(f"[{idx}]", style="bold yellow")
                branch = node.add(label, data=None)
                build_record_tree(branch, item, parent_key=parent_key)
            else:
                label = Text.assemble((f"[{idx}]: ", "bold yellow"), (repr(item), "white"))
                # For primitive lists (e.g. measurements: [0]), use the parent key name
                filter_data = (parent_key, item) if parent_key else None
                node.add_leaf(label, data=filter_data)


class RecordListItem(ListItem):
    def __init__(self, record: dict, index: int) -> None:
        super().__init__(Label(get_record_summary(record, index)))
        self.record = record


class MasterDetailExplorer(App):
    CSS = """
    Input {
        dock: top;
        margin: 1 0 0 0;
    }
    #status {
        dock: top;
        height: 1;
        padding: 0 1;
        color: $text-muted;
    }
    Horizontal {
        height: 1fr;
    }
    ListView {
        width: 35%;
        border: tall $primary;
    }
    /* Keep the highlighted row visible even when Input or Tree has focus */
    ListView > ListItem.--highlight {
        background: $accent 35%;
    }
    ListView:focus > ListItem.--highlight {
        background: $accent;
    }
    Tree {
        width: 65%;
        border: tall $secondary;
    }
    """

    def __init__(self, json_path: str):
        super().__init__()
        self.json_path = Path(json_path)
        self.records: list[dict] = []

    def compose(self) -> ComposeResult:
        yield Header()
        yield Input(
            id="search-input",
            placeholder="Filter by key or key:value (or click any leaf in the tree to filter)...",
        )
        yield Static("Loading dataset...", id="status")
        with Horizontal():
            yield ListView(id="record-list")
            yield Tree("No record selected", id="record-tree")
        yield Footer()

    def on_mount(self) -> None:
        self.load_data()

    @work(thread=True)
    def load_data(self) -> None:
        with self.json_path.open("r", encoding="utf-8") as f:
            data = json.load(f)
            self.records = data if isinstance(data, list) else data.get("records", [])
        self.call_from_thread(self.populate_list, self.records, initial=True)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.apply_filter(event.value.strip())

    def apply_filter(self, raw_query: str) -> None:
        if not self.records:
            return
        if not raw_query:
            self.populate_list(self.records, initial=True)
            return
        self.query_one("#status", Static).update(f"Searching {len(self.records):,} records...")
        self.run_search(raw_query)

    @work(thread=True, exclusive=True)
    def run_search(self, raw_query: str) -> None:
        if ":" in raw_query:
            key_part, val_part = raw_query.split(":", 1)
            key_query = key_part.strip().lower()
            val_query = val_part.strip().lower() or None
        else:
            key_query = raw_query.lower()
            val_query = None

        matches = [r for r in self.records if record_matches(r, key_query, val_query)]
        self.call_from_thread(self.populate_list, matches, query=raw_query)

    async def populate_list(self, matches: list[dict], query: str = "", initial: bool = False) -> None:
        list_view = self.query_one("#record-list", ListView)
        tree = self.query_one("#record-tree", Tree)
        status = self.query_one("#status", Static)

        await list_view.clear()
        tree.clear()
        tree.root.label = "Select a record from the list"

        shown = matches[:MAX_LIST_RESULTS]
        # Await extend() so items are mounted before setting index = 0
        await list_view.extend([RecordListItem(rec, idx) for idx, rec in enumerate(shown)])

        if initial:
            status.update(f"Loaded {len(matches):,} records (showing first {len(shown)}). Type a filter or select a tree node.")
        elif len(matches) > MAX_LIST_RESULTS:
            status.update(f"Found {len(matches):,} matches for '{query}' (showing first {MAX_LIST_RESULTS}).")
        else:
            status.update(f"Found {len(matches):,} matches for '{query}'.")

        if shown:
            list_view.index = 0
            self.display_record_in_tree(shown[0])

    def on_list_view_highlighted(self, event: ListView.Highlighted) -> None:
        if isinstance(event.item, RecordListItem):
            self.display_record_in_tree(event.item.record)

    def on_tree_node_selected(self, event: Tree.NodeSelected) -> None:
        """When a leaf node is clicked or selected with Enter, use its key:value as the active filter."""
        node_data = event.node.data
        if isinstance(node_data, tuple) and len(node_data) == 2:
            key, value = node_data
            query = f"{key}: {value}"
            search_input = self.query_one("#search-input", Input)
            search_input.value = query
            self.apply_filter(query)

    def display_record_in_tree(self, record: dict) -> None:
        tree = self.query_one("#record-tree", Tree)
        tree.clear()
        tree.root.label = get_record_summary(record, 0)
        tree.root.expand()
        build_record_tree(tree.root, record)


if __name__ == "__main__":
    app = MasterDetailExplorer("artwork_data.json")
    app.run()

    
