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

import operator
import re

OPS = {
    ">=": operator.ge,
    "<=": operator.le,
    "!=": operator.ne,
    ">": operator.gt,
    "<": operator.lt,
    "=": operator.eq,
    ":": operator.eq,
}

# Matches: <key> <operator> <value>  OR  just <key>
TERM_PATTERN = re.compile(r"^([a-zA-Z0-9_.-]+)\s*(>=|<=|!=|>|<|=|:)\s*(.+)$")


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

def parse_query_terms(raw_query: str) -> list[tuple[bool, str, str | None, str | None]]:
    """Parses 'key >= 1950 & !exhibitions & !owner: Suomen valtio' into (negated, key, op, val)."""
    terms: list[tuple[bool, str, str | None, str | None]] = []
    for part in raw_query.split("&"):
        part = part.strip()
        if not part:
            continue

        is_negated = part.startswith("!")
        if is_negated:
            part = part[1:].strip()
            if not part:
                continue

        match = TERM_PATTERN.match(part)
        if match:
            key_q, op_str, val_q = match.groups()
            terms.append((is_negated, key_q.strip().lower(), op_str, val_q.strip().lower()))
        else:
            terms.append((is_negated, part.lower(), None, None))
    return terms

def record_matches_all(data: Any, terms: list[tuple[bool, str, str | None, str | None]]) -> bool:
    """Returns True only if the record satisfies EVERY positive and negated criterion."""
    for is_negated, key_q, op_str, val_q in terms:
        matched = record_matches_single(data, key_q, op_str, val_q)
        if is_negated and matched:
            return False
        if not is_negated and not matched:
            return False
    return True

def record_matches_single(data: Any, key_query: str, op_str: str | None, val_query: str | None) -> bool:
    """Strictly matches exact keys and evaluates numeric or exact string comparisons."""
    if isinstance(data, dict):
        for k, v in data.items():
            if not has_content(v):
                continue
            if k.lower() == key_query:
                if op_str is None or val_query is None:
                    return True
                if value_matches(v, op_str, val_query):
                    return True
            if isinstance(v, (dict, list)) and record_matches_single(v, key_query, op_str, val_query):
                return True
    elif isinstance(data, list):
        for item in data:
            if record_matches_single(item, key_query, op_str, val_query):
                return True
    return False


def normalize_str(val: Any) -> str:
    """Collapses repeated spaces/newlines and lowercases for reliable exact matching."""
    return " ".join(str(val).split()).lower()

def value_matches(data: Any, op_str: str, val_query: str) -> bool:
    """Evaluates numeric comparison (<, >, <=, >=) or exact equality (:, =, !=)."""
    if isinstance(data, dict):
        return any(value_matches(v, op_str, val_query) for v in data.values())
    if isinstance(data, list):
        return any(value_matches(item, op_str, val_query) for item in data)

    op_func = OPS[op_str]

    if not isinstance(data, bool):
        try:
            record_num = float(data)
            query_num = float(val_query)
            return op_func(record_num, query_num)
        except (ValueError, TypeError):
            pass

    if op_str in (":", "=", "!="):
        # Strip surrounding quotes if the user or tree click wrapped the value in quotes
        clean_query = normalize_str(val_query.strip("\"'"))
        return op_func(normalize_str(data), clean_query)

    return False

def get_record_summary(record: dict, index: int) -> str:
    # 1. Extract Title (prefer English -> Finnish -> Swedish -> inventoryNumber)
    title = record.get("title", {})
    name = ""
    if isinstance(title, dict):
        name = title.get("fi") or title.get("en") or title.get("sv") or ""
    elif isinstance(title, str):
        name = title
    if not name:
        name = record.get("inventoryNumber") or "Untitled"

    # 2. Collect all unique non-empty familyName values in order
    artists: list[str] = []
    people = record.get("people")
    if isinstance(people, list):
        for person in people:
            if isinstance(person, dict) and person.get("familyName"):
                family_name = str(person["familyName"]).strip()
                if family_name and family_name not in artists:
                    artists.append(family_name)

    if artists:
        return f"{name} — {', '.join(artists)}"
    return str(name)

def build_record_tree(node: TreeNode, data: Any, theme_vars: dict[str, str], parent_key: str = "") -> None:
    """Populates the Tree using active Textual theme colors."""
    branch_color = theme_vars.get("primary", "bold")
    key_color = theme_vars.get("secondary", "bold")
    index_color = theme_vars.get("accent", "bold")
    val_color = theme_vars.get("foreground", "default")

    if isinstance(data, dict):
        for key, value in data.items():
            if not has_content(value):
                continue
            if isinstance(value, (dict, list)):
                label = Text.assemble((str(key), f"bold {branch_color}"), (f" ({len(value)})", "dim"))
                branch = node.add(label, data=None)
                build_record_tree(branch, value, theme_vars, parent_key=str(key))
            else:
                label = Text.assemble((f"{key}: ", f"bold {key_color}"), (repr(value), val_color))
                node.add_leaf(label, data=(str(key), value))

    elif isinstance(data, list):
        for idx, item in enumerate(data):
            if not has_content(item):
                continue
            if isinstance(item, (dict, list)):
                label = Text(f"[{idx}]", style=f"bold {index_color}")
                branch = node.add(label, data=None)
                build_record_tree(branch, item, theme_vars, parent_key=parent_key)
            else:
                label = Text.assemble((f"[{idx}]: ", f"bold {index_color}"), (repr(item), val_color))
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

def extract_all_media_urls(record: dict) -> list[tuple[str, str]]:
    """Returns a list of (250px_thumb_url, 2000px_full_url) pairs for every photo in the record."""
    multimedia = record.get("multimedia")
    results: list[tuple[str, str]] = []

    if isinstance(multimedia, list) and multimedia:
        ordered = sorted(
            multimedia,
            key=lambda m: 0 if isinstance(m, dict) and str(m.get("isRiaDisplayImage")).lower() == "true" else 1,
        )
        for item in ordered:
            paths = find_media_paths(item)
            if not paths:
                continue
            thumb_path = next((p for p in paths if "/250/" in p), paths[0])
            full_path = next((p for p in paths if "/2000/" in p), thumb_path)
            results.append((_to_full_url(thumb_path, "250"), _to_full_url(full_path, "2000")))

    if not results:
        seen: set[str] = set()
        for p in find_media_paths(record):
            thumb = _to_full_url(p, "250")
            if thumb not in seen:
                seen.add(thumb)
                results.append((thumb, _to_full_url(p, "2000")))

    return results

def _to_full_url(path: str, target_size: str) -> str:
    if "/250/" in path and target_size != "250":
        path = path.replace("/250/", f"/{target_size}/")
    if path.startswith("http"):
        return path
    return f"{BASE_GALLERY_URL}/{path.lstrip('/')}"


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
        ("t", "cycle_theme", "Cycle Theme"),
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

    def action_cycle_theme(self) -> None:
        """Cycles through all built-in Textual themes."""
        themes = list(self.available_themes.keys())
        if not themes:
            return
        current_idx = themes.index(self.theme) if self.theme in themes else 0
        next_theme = themes[(current_idx + 1) % len(themes)]
        self.theme = next_theme
        self.query_one("#status", Static).update(f"Theme: {next_theme}")

    def watch_theme(self, new_theme: str) -> None:
        """Re-renders the active tree so node text colors match the new theme."""
        list_view = self.query_one("#record-list", ListView)
        if isinstance(list_view.highlighted_child, RecordListItem):
            self.display_record_in_tree(list_view.highlighted_child.record)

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
                # Reset index to None first so Textual always fires a fresh highlight state even for 1 item
                list_view.index = None
                list_view.index = 0
                if not initial:
                    list_view.focus()

            self.call_after_refresh(select_first)
            self.display_record_in_tree(shown[0])

    def on_list_view_highlighted(self, event: ListView.Highlighted) -> None:
        if isinstance(event.item, RecordListItem):
            self.display_record_in_tree(event.item.record)

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        """Ensures clicking or pressing Enter on a single-item list still selects and displays it."""
        if isinstance(event.item, RecordListItem):
            self.display_record_in_tree(event.item.record)

    def display_record_in_tree(self, record: dict) -> None:
        tree = self.query_one("#record-tree", Tree)
        tree.clear()
        tree.root.label = get_record_summary(record, 0)
        tree.root.expand()
        build_record_tree(tree.root, record, self.theme_variables)

        # Match the attribute and method names used by action_next_image, action_prev_image, and action_open_in_browser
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

        val_str = " ".join(str(val).split())
        if "&" in val_str:
            val_str = f'"{val_str}"'

        new_term = f"{key}: {val_str}"
        search_input = self.query_one(Input)
        existing_parts = [p.strip() for p in search_input.value.split("&") if p.strip()]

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