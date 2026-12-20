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
from textual.containers import Container, Horizontal, Vertical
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


def parse_query_terms(raw_query: str) -> list[tuple[str, str | None]]:
    """Parses 'key1: val1 & key2 & key3: val3' into a list of (key, val_or_none) pairs."""
    terms: list[tuple[str, str | None]] = []
    for part in raw_query.split("&"):
        part = part.strip()
        if not part:
            continue
        if ":" in part:
            k, v = part.split(":", 1)
            key_q = k.strip().lower()
            val_q = v.strip().lower() or None
            if key_q:
                terms.append((key_q, val_q))
        else:
            terms.append((part.lower(), None))
    return terms


def record_matches_all(data: Any, terms: list[tuple[str, str | None]]) -> bool:
    """Returns True only if the record matches EVERY (key, val) filter criterion."""
    return all(record_matches_single(data, key_q, val_q) for key_q, val_q in terms)


def record_matches_single(data: Any, key_query: str, val_query: str | None) -> bool:
    """Recursively checks if a record has a non-empty matching key (and optional value)."""
    if isinstance(data, dict):
        for k, v in data.items():
            if not has_content(v):
                continue
            if key_query in k.lower():
                if val_query is None or value_matches(v, val_query):
                    return True
            if isinstance(v, (dict, list)) and record_matches_single(v, key_query, val_query):
                return True
    elif isinstance(data, list):
        for item in data:
            if record_matches_single(item, key_query, val_query):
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


def build_gallery_url(path: str) -> str:
    if path.startswith("http"):
        return path
    return f"{BASE_GALLERY_URL}/{path.lstrip('/')}"


def extract_media_pairs(record: dict) -> list[tuple[str, str]]:
    """Returns a list of (250px_thumb_url, 2000px_full_url) for every image in the record."""
    multimedia = record.get("multimedia")
    items = multimedia if isinstance(multimedia, list) and multimedia else [record]

    # Sort so primary display images (isRiaDisplayImage == "true") appear first
    sorted_items = sorted(
        items,
        key=lambda m: 0 if isinstance(m, dict) and str(m.get("isRiaDisplayImage")).lower() == "true" else 1,
    )

    pairs: list[tuple[str, str]] = []
    seen_thumbs: set[str] = set()

    for item in sorted_items:
        paths = find_media_paths(item)
        if not paths:
            continue

        thumb_path = next((p for p in paths if "/250/" in p), paths[0])
        full_path = next((p for p in paths if "/2000/" in p), None)
        if not full_path:
            full_path = thumb_path.replace("/250/", "/2000/") if "/250/" in thumb_path else thumb_path

        thumb_url = build_gallery_url(thumb_path)
        full_url = build_gallery_url(full_path)

        if thumb_url not in seen_thumbs:
            seen_thumbs.add(thumb_url)
            pairs.append((thumb_url, full_url))

    return pairs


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
        ("o", "open_in_browser", "Open 2000px in Browser"),
        ("n", "next_image", "Next Image"),
        ("p", "prev_image", "Prev Image"),
        ("c", "clear_filters", "Clear Filters"),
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
        self.media_pairs: list[tuple[str, str]] = []
        self.media_index: int = 0
  
    def compose(self) -> ComposeResult:
        yield Header()
        yield Input(placeholder="Filter by key or key:value — or select any tree node to filter...")
        yield Static("Loading dataset...", id="status")

        with Horizontal():
            yield ListView(id="record-list")
            yield Tree("No record selected", id="record-tree")
            with Container(id="preview-pane"):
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
        terms = parse_query_terms(raw_query)
        if not terms:
            self.call_from_thread(self.populate_list, self.records, initial=True)
            return

        matches = [r for r in self.records if record_matches_all(r, terms)]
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

        # Load all available images for this record and reset to index 0
        self.media_pairs = extract_media_pairs(record)
        self.media_index = 0
        self.update_current_image()

    def update_current_image(self) -> None:
        preview = self.query_one("#artwork-preview", TextualImage)
        preview_pane = self.query_one("#preview-pane", Container)

        if not self.media_pairs:
            preview.image = None
            preview_pane.border_title = "No Image"
            return

        total = len(self.media_pairs)
        thumb_url, _ = self.media_pairs[self.media_index]
        # Show image counter right on the preview pane's top border (e.g. "Image 1 / 4")
        preview_pane.border_title = f"Image {self.media_index + 1} / {total}"
        self.fetch_preview_image(thumb_url)

    def action_next_image(self) -> None:
        if len(self.media_pairs) <= 1:
            return
        self.media_index = (self.media_index + 1) % len(self.media_pairs)
        self.update_current_image()

    def action_prev_image(self) -> None:
        if len(self.media_pairs) <= 1:
            return
        self.media_index = (self.media_index - 1) % len(self.media_pairs)
        self.update_current_image()


    def on_tree_node_selected(self, event: Tree.NodeSelected) -> None:
        """Appends the selected key:value pair to the active '&'-separated filters."""
        if event.node.allow_expand:
            return

        node_data = event.node.data
        if not isinstance(node_data, tuple) or len(node_data) != 2:
            return

        key, val = node_data
        if not key or val is None:
            return

        new_term = f"{key}: {val}"
        search_input = self.query_one(Input)
        existing_parts = [p.strip() for p in search_input.value.split("&") if p.strip()]

        # Avoid adding the exact same filter twice
        if not any(p.lower() == new_term.lower() for p in existing_parts):
            existing_parts.append(new_term)

        combined_query = " & ".join(existing_parts)
        search_input.value = combined_query
        self.trigger_filter(combined_query)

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

    def action_clear_filters(self) -> None:
        """Clears all active search filters and restores the full dataset."""
        search_input = self.query_one(Input)
        search_input.value = ""
        self.populate_list(self.records, initial=True)

    def _apply_image(self, pil_image: Image.Image | None) -> None:
        self.query_one("#artwork-preview", TextualImage).image = pil_image

    def action_open_in_browser(self) -> None:
        if not self.media_pairs:
            self.query_one("#status", Static).update("No image URL found for the selected record.")
            return
        _, full_url = self.media_pairs[self.media_index]
        webbrowser.open(full_url)
        self.query_one("#status", Static).update(
            f"Opened image {self.media_index + 1}/{len(self.media_pairs)}: {full_url}"
        )
    
if __name__ == "__main__":
    app = MasterDetailExplorer("artwork_data.json")
    app.run()