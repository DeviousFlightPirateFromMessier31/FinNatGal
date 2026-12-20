from io import BytesIO
import json
from pathlib import Path
from typing import Any
import webbrowser

import httpx
from PIL import Image
from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical
from textual.widgets import Header, Footer, Input, ListView, ListItem, Label, Tree, Static
from textual.widgets.tree import TreeNode
from textual_image.widget import Image as TextualImage

MAX_LIST_RESULTS = 500
BASE_GALLERY_URL = "https://kokoelma.kansallisgalleria.fi"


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
    """Populates the Tree and stores (filter_key, value) ONLY on leaf nodes."""
    if isinstance(data, dict):
        for key, value in data.items():
            if not has_content(value):
                continue
            if isinstance(value, (dict, list)):
                label = Text.assemble((str(key), "bold cyan"), (f" ({len(value)})", "dim"))
                # Keep data=None on branches so expanding them never triggers a search
                branch = node.add(label, data=None)
                build_record_tree(branch, value, parent_key=str(key))
            else:
                label = Text.assemble((f"{key}: ", "bold green"), (repr(value), "white"))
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
                filter_data = (parent_key, item) if parent_key else None
                node.add_leaf(label, data=filter_data)


def extract_media_url(record: dict, preferred_size: str = "250") -> str | None:
    """Finds a media-assets path in the record, preferring `preferred_size` (e.g. '250' or '2000')."""
    paths = find_media_paths(record.get("multimedia")) or find_media_paths(record)
    if not paths:
        return None

    # 1. Check if the JSON explicitly lists the requested size (e.g. '/2000/')
    chosen = next((p for p in paths if f"/{preferred_size}/" in p), None)

    # 2. Otherwise take the first available path and swap its size segment (e.g. /250/ -> /2000/)
    if not chosen:
        base_path = paths[0]
        if "/250/" in base_path and preferred_size != "250":
            chosen = base_path.replace("/250/", f"/{preferred_size}/")
        else:
            chosen = base_path

    if chosen.startswith("http"):
        return chosen
    return f"{BASE_GALLERY_URL}/{chosen.lstrip('/')}"


def find_media_paths(data: Any) -> list[str]:
    """Recursively collects all 'media-assets/...' strings anywhere inside a record."""
    paths: list[str] = []
    if isinstance(data, str) and "media-assets/" in data:
        paths.append(data)
    elif isinstance(data, dict):
        for v in data.values():
            paths.extend(find_media_paths(v))
    elif isinstance(data, list):
        for item in data:
            paths.extend(find_media_paths(item))
    return paths



class RecordListItem(ListItem):
    def __init__(self, record: dict, index: int) -> None:
        super().__init__(Label(get_record_summary(record, index)))
        self.record = record


class MasterDetailExplorer(App):
    BINDINGS = [
        ("o", "open_in_browser", "Open Image in Browser"),
    ]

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
        width: 30%;
        border: tall $primary;
    }
    ListView > ListItem.--highlight {
        background: $accent 35%;
    }
    ListView:focus > ListItem.--highlight {
        background: $accent;
    }
    Tree {
        width: 45%;
        border: tall $secondary;
    }
    #preview-pane {
        width: 25%;
        height: 100%;
        border: tall $accent;
        padding: 1;
        align: center middle;
    }
    #artwork-preview {
        width: 100%;
        height: auto;
        max-height: 100%;
    }

    """

    def __init__(self, json_path: str):
        super().__init__()
        self.json_path = Path(json_path)
        self.records: list[dict] = []
        self.current_image_url: str | None = None

    def compose(self) -> ComposeResult:
        yield Header()
        yield Input(placeholder="Filter by key or key:value — or select any tree node to filter...")
        yield Static("Loading dataset...", id="status")

        with Horizontal():
            yield ListView(id="record-list")
            yield Tree("No record selected", id="record-tree")
            with Vertical(id="preview-pane"):
                yield TextualImage(id="artwork-preview")

        yield Footer()

    def on_mount(self) -> None:
        self.load_data()

    @work(thread=True)
    def load_data(self) -> None:
        try:
            with self.json_path.open("r", encoding="utf-8") as f:
                data = json.load(f)
                self.records = data if isinstance(data, list) else data.get("records", [])
            self.call_from_thread(self.populate_list, self.records, initial=True)
        except Exception as e:
            self.call_from_thread(
                self.query_one("#status", Static).update,
                f"Error loading {self.json_path}: {e}",
            )

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.trigger_filter(event.value.strip())

    def trigger_filter(self, raw_query: str) -> None:
        if not self.records:
            return
        if not raw_query:
            self.populate_list(self.records, initial=True)
            return
        self.query_one("#status", Static).update(f"Searching {len(self.records):,} records for '{raw_query}'...")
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

    def populate_list(self, matches: list[dict], query: str = "", initial: bool = False) -> None:
        list_view = self.query_one("#record-list", ListView)
        tree = self.query_one("#record-tree", Tree)
        status = self.query_one("#status", Static)

        list_view.clear()
        tree.clear()
        tree.root.label = "Select a record from the list"

        shown = matches[:MAX_LIST_RESULTS]
        list_view.extend([RecordListItem(rec, idx) for idx, rec in enumerate(shown)])

        if initial:
            status.update(f"Loaded {len(matches):,} records (showing first {len(shown)}). Type a filter or select a tree node.")
        elif len(matches) > MAX_LIST_RESULTS:
            status.update(f"Found {len(matches):,} matches for '{query}' (showing first {MAX_LIST_RESULTS}).")
        else:
            status.update(f"Found {len(matches):,} matches for '{query}'.")

        if shown:
            def select_first() -> None:
                list_view.index = 0
                if not initial:
                    list_view.focus()

            self.call_after_refresh(select_first)
            self.display_record_in_tree(shown[0])

    def on_list_view_highlighted(self, event: ListView.Highlighted) -> None:
        if isinstance(event.item, RecordListItem):
            self.display_record_in_tree(event.item.record)

    def display_record_in_tree(self, record: dict) -> None:
        tree = self.query_one("#record-tree", Tree)
        tree.clear()
        tree.root.label = get_record_summary(record, 0)
        tree.root.expand()
        build_record_tree(tree.root, record)

        # Store the 2000px URL for browser viewing, and fetch the 250px thumbnail for the terminal
        self.current_image_url = extract_media_url(record, preferred_size="2000")
        thumb_url = extract_media_url(record, preferred_size="250")

        preview = self.query_one("#artwork-preview", TextualImage)
        if thumb_url:
            self.fetch_preview_image(thumb_url)
        else:
            preview.image = None

    def on_tree_node_selected(self, event: Tree.NodeSelected) -> None:
        # Ignore expandable branches; only filter when a leaf key:value is selected
        if event.node.allow_expand:
            return

        node_data = event.node.data
        if not isinstance(node_data, tuple) or len(node_data) != 2:
            return

        key, val = node_data
        if not key or val is None:
            return

        query = f"{key}: {val}"
        search_input = self.query_one(Input)
        search_input.value = query
        self.trigger_filter(query)


    @work(thread=True, exclusive=True)
    def fetch_preview_image(self, url: str) -> None:
        try:
            response = httpx.get(url, follow_redirects=True, timeout=10.0)
            response.raise_for_status()
            pil_image = Image.open(BytesIO(response.content))
            self.call_from_thread(self._apply_image, pil_image)
        except Exception as e:
            self.call_from_thread(self._apply_image, None)
            self.call_from_thread(
                self.query_one("#status", Static).update,
                f"Image load failed ({url}): {e}",
            )

    def _apply_image(self, pil_image: Image.Image | None) -> None:
        self.query_one("#artwork-preview", TextualImage).image = pil_image
    
    def action_open_in_browser(self) -> None:
        if not self.current_image_url:
            self.query_one("#status", Static).update("No image URL found for the selected record.")
            return
        webbrowser.open(self.current_image_url)
        self.query_one("#status", Static).update(f"Opened 2000px image: {self.current_image_url}")

    
if __name__ == "__main__":
    app = MasterDetailExplorer("artwork_data.json")
    app.run()