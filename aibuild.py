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
    """Formats a short one-line summary for the ListView."""
    obj_id = record.get("objectId", index)
    title = record.get("title", {})
    name = ""
    if isinstance(title, dict):
        name = title.get("en") or title.get("fi") or title.get("sv") or ""
    if not name:
        name = record.get("inventoryNumber", "Untitled")
    return f"#{obj_id} — {name}"


def populate_tree(node: TreeNode, data: Any) -> None:
    """Recursively populates a single record's non-empty keys and values."""
    if isinstance(data, dict):
        for key, value in data.items():
            if not has_content(value):
                continue
            if isinstance(value, (dict, list)):
                label = Text.assemble((str(key), "bold cyan"), (f" ({len(value)})", "dim"))
                branch = node.add(label, data=value, expand=True)
                populate_tree(branch, value)
            else:
                label = Text.assemble((f"{key}: ", "bold green"), (repr(value), "white"))
                node.add_leaf(label, data=value)
    elif isinstance(data, list):
        for idx, item in enumerate(data):
            if not has_content(item):
                continue
            if isinstance(item, (dict, list)):
                label = Text(f"[{idx}]", style="bold yellow")
                branch = node.add(label, data=item, expand=True)
                populate_tree(branch, item)
            else:
                label = Text.assemble((f"[{idx}]: ", "bold yellow"), (repr(item), "white"))
                node.add_leaf(label, data=item)


class RecordItem(ListItem):
    """A ListItem that holds a reference to its raw dictionary record."""
    def __init__(self, record: dict, index: int) -> None:
        super().__init__(Label(get_record_summary(record, index)))
        self.record = record


class MasterDetailApp(App):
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
        border-right: solid $primary;
    }
    Tree {
        width: 65%;
        padding: 0 1;
    }
    """

    def __init__(self, json_path: str):
        super().__init__()
        self.json_path = Path(json_path)
        self.records: list[dict] = []

    def compose(self) -> ComposeResult:
        yield Header()
        yield Input(placeholder="Filter by key (e.g. 'exhibitions') or key:value (e.g. 'en: portrait')...")
        yield Static("Loading dataset...", id="status")
        with Horizontal():
            yield ListView(id="record-list")
            yield Tree("Select a record to inspect", id="record-tree")
        yield Footer()

    def on_mount(self) -> None:
        self.load_data()

    @work(thread=True)
    def load_data(self) -> None:
        with self.json_path.open("r", encoding="utf-8") as f:
            data = json.load(f)
            self.records = data if isinstance(data, list) else data.get("records", [])
        self.call_from_thread(self.update_status, f"Loaded {len(self.records):,} records. Type above and press Enter.")

    def update_status(self, text: str) -> None:
        self.query_one("#status", Static).update(text)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        raw_query = event.value.strip()
        if not raw_query or not self.records:
            return
        self.update_status(f"Searching {len(self.records):,} records...")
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
        self.call_from_thread(self.update_list, matches, raw_query)

    def update_list(self, matches: list[dict], query: str) -> None:
        list_view = self.query_one("#record-list", ListView)
        tree = self.query_one("#record-tree", Tree)
        
        list_view.clear()
        tree.clear()
        tree.root.label = "Select a record to inspect"

        shown = matches[:MAX_LIST_RESULTS]
        list_view.extend([RecordItem(record, idx) for idx, record in enumerate(shown)])

        if len(matches) > MAX_LIST_RESULTS:
            self.update_status(f"Found {len(matches):,} matches for '{query}' (showing first {MAX_LIST_RESULTS}).")
        else:
            self.update_status(f"Found {len(matches):,} matches for '{query}'.")

    def on_list_view_highlighted(self, event: ListView.Highlighted) -> None:
        """Triggered automatically whenever the highlighted item in the ListView changes."""
        if not isinstance(event.item, RecordItem):
            return

        record = event.item.record
        tree = self.query_one("#record-tree", Tree)
        
        tree.clear()
        tree.root.label = get_record_summary(record, 0)
        tree.root.expand()
        populate_tree(tree.root, record)


if __name__ == "__main__":
    app = MasterDetailApp("artwork_data.json")
    app.run()
