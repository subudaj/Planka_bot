from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any

import httpx

from src.config import Settings
from src.planka.http_debug_log import is_get_list_cards_path, write_planka_http_dump
from src.planka.mappers import normalize_name

logger = logging.getLogger(__name__)


class PlankaInvalidJsonError(RuntimeError):
    """HTTP status OK, но тело ответа не удалось разобрать как ожидаемый JSON."""


def _json_object_from_text(
    method: str,
    path: str,
    text: str,
    response: httpx.Response,
    url: str,
) -> dict[str, Any]:
    if not text.strip():
        return {}
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        content_type = response.headers.get("content-type", "")
        preview = text[:400].replace("\n", " ")
        logger.error(
            "Planka non-JSON response %s: status=%s content_type=%r preview=%r",
            url,
            response.status_code,
            content_type,
            preview,
        )
        if not is_get_list_cards_path(path):
            dump_path = write_planka_http_dump(
                method=method,
                path=path,
                url=url,
                response=response,
                body_text=text,
                note="json_decode_error",
            )
            if dump_path is not None:
                logger.info("Planka HTTP dump сохранён: %s", dump_path)
        raise PlankaInvalidJsonError(
            f"Planka API returned non-JSON body for {url}: {exc}"
        ) from exc
    if isinstance(data, dict):
        return data
    if isinstance(data, list):
        return {"items": data}
    return {}


def _list_name_matches_query(column_name: str, raw_list_name: Any) -> bool:
    """Снимок доски подставляет «Без названия», если в API имя колонки пустое — поиск должен совпадать."""
    target = normalize_name(column_name)
    actual = normalize_name(raw_list_name or "")
    if actual == target:
        return True
    if target == normalize_name("Без названия") and not str(raw_list_name or "").strip():
        return True
    return False


@dataclass(frozen=True)
class BoardScope:
    board_id: str
    default_list_id: str | None = None


class PlankaClient:
    def __init__(self, settings: Settings, scope: BoardScope | None = None) -> None:
        self._settings = settings
        self._scope = scope
        self._headers = self._build_headers(settings)
        self._base_url = settings.planka_base_url.rstrip("/")

    def scoped(self, board_id: str, default_list_id: str | None) -> PlankaClient:
        return PlankaClient(self._settings, BoardScope(board_id=board_id, default_list_id=default_list_id))

    def _board_id(self) -> str:
        if self._scope is not None:
            return self._scope.board_id
        return self._settings.planka_board_id

    def _default_list_id(self) -> str:
        if self._scope is not None and self._scope.default_list_id:
            return self._scope.default_list_id
        return self._settings.planka_default_list_id

    @staticmethod
    def _build_headers(settings: Settings) -> dict[str, str]:
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if settings.planka_auth_mode == "api_key":
            headers["X-Api-Key"] = settings.planka_api_key
        else:
            headers["Authorization"] = f"Bearer {settings.planka_bearer_token}"
        return headers

    async def _request(
        self,
        method: str,
        path: str,
        json: dict[str, Any] | None = None,
        retries: int = 3,
    ) -> dict[str, Any]:
        url = f"{self._base_url}{path}"
        last_error: Exception | None = None
        for attempt in range(1, retries + 1):
            try:
                async with httpx.AsyncClient(timeout=self._settings.http_timeout_seconds) as client:
                    response = await client.request(
                        method,
                        url,
                        headers=self._headers,
                        json=json,
                    )
                    response.raise_for_status()
                    text = response.text
                    if is_get_list_cards_path(path):
                        dump_path = write_planka_http_dump(
                            method=method,
                            path=path,
                            url=url,
                            response=response,
                            body_text=text,
                            note="GET_list_cards_raw",
                        )
                        if dump_path is not None:
                            logger.info("Planka HTTP dump (карточки колонки): %s", dump_path)
                    return _json_object_from_text(method, path, text, response, url)
            except (httpx.TimeoutException, httpx.TransportError, httpx.HTTPStatusError) as exc:
                last_error = exc
                if attempt >= retries:
                    break
                await asyncio.sleep(0.5 * attempt)
                logger.warning("Planka request retry %s/%s: %s", attempt, retries, url)
        raise RuntimeError(f"Planka API request failed: {last_error}") from last_error

    async def get_board_context(self) -> dict[str, Any]:
        return await self._request("GET", f"/api/boards/{self._board_id()}")

    async def create_board_in_project(self, project_id: str, name: str) -> dict[str, Any]:
        payload: dict[str, Any] = {"name": (name or "Board")[:128], "position": 65535}
        return await self._request("POST", f"/api/projects/{project_id}/boards", json=payload)

    async def ensure_default_list_id(self) -> str | None:
        """First list on the board, or create \"Inbox\" if there are none."""
        lists = await self.get_board_lists()
        if lists:
            lists.sort(key=lambda x: x.get("position") or 0)
            lid = lists[0].get("id")
            return str(lid) if lid is not None else None
        created = await self.create_list("Inbox")
        lid = (created.get("item") or {}).get("id")
        return str(lid) if lid is not None else None

    async def get_board_lists(self) -> list[dict[str, Any]]:
        board = await self.get_board_context()
        included = board.get("included", {})
        lists = included.get("lists", [])
        if isinstance(lists, list):
            return lists
        return []

    async def get_cards_for_list(self, list_id: str) -> list[dict[str, Any]]:
        try:
            data = await self._request("GET", f"/api/lists/{list_id}/cards")
        except PlankaInvalidJsonError as exc:
            logger.warning("Cards for list %s unavailable (invalid JSON): %s", list_id, exc)
            return []
        items = data.get("items", [])
        if isinstance(items, list):
            return items
        return []

    async def get_all_cards_on_board(self) -> list[dict[str, Any]]:
        """
        Все карточки доски без дублей.
        В некоторых ответах GET /boards/:id блок included.cards пустой — добираем через /lists/:id/cards.
        """
        seen: set[str] = set()
        out: list[dict[str, Any]] = []
        board = await self.get_board_context()
        included = board.get("included", {})
        raw_cards = included.get("cards", [])
        if isinstance(raw_cards, list):
            for card in raw_cards:
                cid = card.get("id")
                if cid is None:
                    continue
                sid = str(cid)
                if sid in seen:
                    continue
                seen.add(sid)
                out.append(card)
        for lst in await self.get_board_lists():
            lid = lst.get("id")
            if lid is None:
                continue
            for card in await self.get_cards_for_list(str(lid)):
                cid = card.get("id")
                if cid is None:
                    continue
                sid = str(cid)
                if sid in seen:
                    continue
                seen.add(sid)
                out.append(card)
        return out

    async def get_card(self, card_id: str) -> dict[str, Any]:
        return await self._request("GET", f"/api/cards/{card_id}")

    async def get_card_tasks(self, card_id: str) -> list[dict[str, Any]]:
        data = await self.get_card(card_id)
        included = data.get("included", {})
        items = included.get("tasks", [])
        if isinstance(items, list):
            return items
        return []

    async def get_card_actions(self, card_id: str) -> list[dict[str, Any]]:
        # Not all Planka deployments expose the same action/comment endpoints.
        # Build a unified action list and append comments from /comments when available.
        actions: list[dict[str, Any]] = []
        try:
            data = await self._request("GET", f"/api/cards/{card_id}/actions")
            items = data.get("items", [])
            if isinstance(items, list):
                actions = items
        except RuntimeError:
            actions = []

        try:
            comments = await self._request("GET", f"/api/cards/{card_id}/comments")
            raw_items = comments.get("items", [])
            if isinstance(raw_items, list):
                comment_actions = [
                    {
                        "id": row.get("id"),
                        "type": "commentCard",
                        "data": {"text": row.get("text", "")},
                    }
                    for row in raw_items
                    if isinstance(row, dict)
                ]
                existing_ids = {str(item.get("id")) for item in actions if isinstance(item, dict)}
                for item in comment_actions:
                    item_id = str(item.get("id"))
                    if item_id not in existing_ids:
                        actions.append(item)
        except RuntimeError:
            pass

        return actions

    async def create_list(self, name: str, list_type: str = "active") -> dict[str, Any]:
        payload: dict[str, Any] = {"type": list_type, "position": 65535, "name": name}
        return await self._request(
            "POST",
            f"/api/boards/{self._board_id()}/lists",
            json=payload,
        )

    async def update_list(self, list_id: str, name: str) -> dict[str, Any]:
        payload = {"name": name}
        return await self._request("PATCH", f"/api/lists/{list_id}", json=payload)

    async def delete_list(self, list_id: str) -> dict[str, Any]:
        return await self._request("DELETE", f"/api/lists/{list_id}")

    async def create_card(
        self,
        title: str,
        description: str | None = None,
        list_id: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "type": "project",
            "name": title,
            "position": 65535,
        }
        if description:
            payload["description"] = description
        target_list_id = list_id or self._default_list_id()
        return await self._request("POST", f"/api/lists/{target_list_id}/cards", json=payload)

    async def update_card(
        self,
        card_id: str,
        title: str | None = None,
        description: str | None = None,
        list_id: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if title is not None:
            payload["name"] = title
        if description is not None:
            payload["description"] = description
        if list_id is not None:
            payload["listId"] = list_id
            payload["position"] = 65535
        return await self._request("PATCH", f"/api/cards/{card_id}", json=payload)

    async def delete_card(self, card_id: str) -> dict[str, Any]:
        return await self._request("DELETE", f"/api/cards/{card_id}")

    async def move_card(self, card_id: str, list_id: str) -> dict[str, Any]:
        payload = {"listId": list_id, "position": 65535}
        return await self._request("PATCH", f"/api/cards/{card_id}", json=payload)

    async def add_comment(self, card_id: str, text: str) -> dict[str, Any]:
        payload = {"text": text}
        try:
            return await self._request("POST", f"/api/cards/{card_id}/comment-actions", json=payload)
        except RuntimeError as exc:
            # Compatibility fallback for Planka versions using /comments endpoint.
            if self._is_not_found_error(exc):
                return await self._request("POST", f"/api/cards/{card_id}/comments", json=payload)
            raise

    async def get_comments_for_card(self, card_id: str) -> list[dict[str, Any]]:
        actions = await self.get_card_actions(card_id)
        return [a for a in actions if a.get("type") == "commentCard"]

    async def get_last_comment_on_card(self, card_id: str) -> dict[str, Any] | None:
        comments = await self.get_comments_for_card(card_id)
        if not comments:
            return None
        return comments[-1]

    async def find_comment_on_card_by_text(self, card_id: str, text_part: str) -> dict[str, Any] | None:
        comments = await self.get_comments_for_card(card_id)
        target = normalize_name(text_part)
        for item in reversed(comments):
            data = item.get("data") or {}
            text = str(data.get("text") or "")
            if target and target in normalize_name(text):
                return item
        return None

    async def update_comment(self, comment_action_id: str, text: str) -> dict[str, Any]:
        payload = {"text": text}
        try:
            return await self._request("PATCH", f"/api/comment-actions/{comment_action_id}", json=payload)
        except RuntimeError as exc:
            if self._is_not_found_error(exc):
                return await self._request("PATCH", f"/api/comments/{comment_action_id}", json=payload)
            raise

    async def delete_comment(self, comment_action_id: str) -> dict[str, Any]:
        try:
            return await self._request("DELETE", f"/api/comment-actions/{comment_action_id}")
        except RuntimeError as exc:
            if self._is_not_found_error(exc):
                return await self._request("DELETE", f"/api/comments/{comment_action_id}")
            raise

    @staticmethod
    def _is_not_found_error(error: RuntimeError) -> bool:
        message = str(error)
        return "404" in message or "E_NOT_FOUND" in message

    async def create_task_list(self, card_id: str, name: str = "Checklist") -> dict[str, Any]:
        payload = {"position": 65535, "name": name, "showOnFrontOfCard": True}
        return await self._request("POST", f"/api/cards/{card_id}/task-lists", json=payload)

    async def update_task_list(self, task_list_id: str, name: str) -> dict[str, Any]:
        return await self._request("PATCH", f"/api/task-lists/{task_list_id}", json={"name": name})

    async def delete_task_list(self, task_list_id: str) -> dict[str, Any]:
        return await self._request("DELETE", f"/api/task-lists/{task_list_id}")

    async def add_task(self, task_list_id: str, name: str, is_completed: bool = False) -> dict[str, Any]:
        payload = {"position": 65535, "name": name, "isCompleted": is_completed}
        return await self._request("POST", f"/api/task-lists/{task_list_id}/tasks", json=payload)

    async def update_task(self, task_id: str, name: str | None = None, is_completed: bool | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if name is not None:
            payload["name"] = name
        if is_completed is not None:
            payload["isCompleted"] = is_completed
        return await self._request("PATCH", f"/api/tasks/{task_id}", json=payload)

    async def delete_task(self, task_id: str) -> dict[str, Any]:
        return await self._request("DELETE", f"/api/tasks/{task_id}")

    async def resolve_list_id_by_name(self, column_name: str) -> str | None:
        board = await self.get_board_context()
        included = board.get("included", {})
        lists = included.get("lists", [])
        if not isinstance(lists, list):
            return None
        for item in sorted(lists, key=lambda x: x.get("position") or 0):
            if _list_name_matches_query(column_name, item.get("name")):
                lid = item.get("id")
                return str(lid) if lid is not None else None
        return None

    async def list_column_candidates(self, column_name: str) -> list[tuple[str, str, float]]:
        """Возвращает (list_id, имя, score 0..1) по убыванию схожести с запросом."""
        board = await self.get_board_context()
        included = board.get("included", {})
        lists = included.get("lists", [])
        if not isinstance(lists, list):
            return []
        target = normalize_name(column_name)
        if not target:
            return []
        scored: list[tuple[str, str, float]] = []
        for item in lists:
            lid = item.get("id")
            name = str(item.get("name") or "")
            if lid is None or not name.strip():
                continue
            n = normalize_name(name)
            if not n:
                continue
            ratio = SequenceMatcher(None, target, n).ratio()
            if target in n or n in target:
                ratio = max(ratio, 0.9)
            scored.append((str(lid), name, ratio))
        scored.sort(key=lambda x: -x[2])
        return scored

    async def find_card_by_title(self, title: str) -> dict[str, Any] | None:
        board = await self.get_board_context()
        included = board.get("included", {})
        cards = included.get("cards", [])
        normalized_target = normalize_name(title)
        for card in cards:
            if normalize_name(card.get("name", "")) == normalized_target:
                return card
        return None

    async def resolve_label_ids_by_names(self, label_names: list[str]) -> tuple[list[str], list[str]]:
        if not label_names:
            return [], []
        board = await self.get_board_context()
        included = board.get("included", {})
        labels = included.get("labels", [])
        out: list[str] = []
        missing: list[str] = []
        for name in label_names:
            target = normalize_name(name)
            found_id = None
            for lab in labels:
                if normalize_name(lab.get("name", "") or "") == target:
                    found_id = lab.get("id")
                    break
            if found_id:
                if found_id not in out:
                    out.append(found_id)
            else:
                missing.append(name)
        return out, missing

    async def find_label_by_name(self, label_name: str) -> dict[str, Any] | None:
        board = await self.get_board_context()
        included = board.get("included", {})
        labels = included.get("labels", [])
        target = normalize_name(label_name)
        for lab in labels:
            if normalize_name(lab.get("name", "") or "") == target:
                return lab
        return None

    async def create_label(self, name: str, color: str = "berry-red") -> dict[str, Any]:
        payload = {"name": name, "position": 65535, "color": color}
        return await self._request(
            "POST",
            f"/api/boards/{self._board_id()}/labels",
            json=payload,
        )

    async def update_label(
        self,
        label_id: str,
        *,
        name: str | None = None,
        color: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if name is not None:
            payload["name"] = name
        if color is not None:
            payload["color"] = color
        if not payload:
            raise ValueError("update_label requires at least one of: name, color")
        return await self._request("PATCH", f"/api/labels/{label_id}", json=payload)

    async def delete_label(self, label_id: str) -> dict[str, Any]:
        return await self._request("DELETE", f"/api/labels/{label_id}")

    async def get_label_ids_on_card(self, card_id: str) -> list[str]:
        board = await self.get_board_context()
        included = board.get("included", {})
        pairs = included.get("cardLabels", [])
        result: list[str] = []
        for cl in pairs:
            if cl.get("cardId") == card_id:
                lid = cl.get("labelId")
                if lid:
                    result.append(lid)
        return result

    async def set_card_labels_by_names(self, card_id: str, label_names: list[str]) -> list[str]:
        """Sets labels on card to match names; returns label names not found on the board."""
        desired, missing = await self.resolve_label_ids_by_names(label_names)
        if label_names and not desired:
            return missing
        current = await self.get_label_ids_on_card(card_id)
        for lid in current:
            if lid not in desired:
                await self.remove_label_from_card(card_id, lid)
        for lid in desired:
            if lid not in current:
                await self.add_label_to_card(card_id, lid)
        return missing

    async def add_label_to_card(self, card_id: str, label_id: str) -> dict[str, Any]:
        return await self._request(
            "POST",
            f"/api/cards/{card_id}/card-labels",
            json={"labelId": label_id},
        )

    async def remove_label_from_card(self, card_id: str, label_id: str) -> dict[str, Any]:
        path = f"/api/cards/{card_id}/card-labels/labelId:{label_id}"
        return await self._request("DELETE", path)

    async def find_task_on_card_by_name(self, card_id: str, task_name: str) -> dict[str, Any] | None:
        target = normalize_name(task_name)
        if not target:
            return None

        # Per-card reads are usually fresher right after checklist creation.
        for attempt in range(3):
            try:
                tasks = await self.get_card_tasks(card_id)
            except Exception:
                tasks = []
            for task in tasks:
                if normalize_name(task.get("name", "") or "") == target:
                    return task
            if attempt < 2:
                await asyncio.sleep(0.25)

        board = await self.get_board_context()
        included = board.get("included", {})
        tasks = included.get("tasks", [])
        for task in tasks:
            if task.get("cardId") != card_id:
                continue
            if normalize_name(task.get("name", "") or "") == target:
                return task
        return None

    async def find_task_in_checklist_by_name(
        self,
        card_id: str,
        checklist_name: str,
        task_name: str,
    ) -> dict[str, Any] | None:
        """Сначала чек-лист на карточке, затем пункт только внутри него (без коллизий имён между списками)."""
        tl = await self.find_task_list_on_card_by_name(card_id, checklist_name)
        if not tl or tl.get("id") is None:
            return None
        tl_id = str(tl["id"])
        target = normalize_name(task_name)
        if not target:
            return None

        for attempt in range(3):
            try:
                tasks = await self.get_card_tasks(card_id)
            except Exception:
                tasks = []
            for task in tasks:
                if str(task.get("taskListId") or "") != tl_id:
                    continue
                if normalize_name(task.get("name", "") or "") == target:
                    return task
            if attempt < 2:
                await asyncio.sleep(0.25)

        board = await self.get_board_context()
        included = board.get("included", {})
        tasks = included.get("tasks", [])
        if isinstance(tasks, list):
            for task in tasks:
                if task.get("cardId") != card_id:
                    continue
                if str(task.get("taskListId") or "") != tl_id:
                    continue
                if normalize_name(task.get("name", "") or "") == target:
                    return task
        return None

    async def get_task_lists_for_card(self, card_id: str) -> list[dict[str, Any]]:
        board = await self.get_board_context()
        included = board.get("included", {})
        lists = included.get("taskLists", [])
        out = [tl for tl in lists if str(tl.get("cardId") or "") == str(card_id)]
        out.sort(key=lambda x: x.get("position") or 0)
        return out

    async def find_task_list_on_card_by_name(self, card_id: str, task_list_name: str) -> dict[str, Any] | None:
        target = normalize_name(task_list_name)
        if not target:
            return None

        for attempt in range(3):
            try:
                card = await self.get_card(card_id)
                included = card.get("included", {})
                lists = included.get("taskLists", [])
            except Exception:
                lists = []
            if isinstance(lists, list):
                for task_list in lists:
                    if normalize_name(task_list.get("name", "") or "") == target:
                        return task_list
            if attempt < 2:
                await asyncio.sleep(0.25)

        lists = await self.get_task_lists_for_card(card_id)
        for task_list in lists:
            if normalize_name(task_list.get("name", "") or "") == target:
                return task_list
        return None

    async def get_first_task_list_id_for_card(self, card_id: str) -> str | None:
        board = await self.get_board_context()
        included = board.get("included", {})
        lists = included.get("taskLists", [])
        card_lists = [tl for tl in lists if tl.get("cardId") == card_id]
        if not card_lists:
            return None
        card_lists.sort(key=lambda x: x.get("position") or 0)
        return card_lists[0].get("id")

    async def get_last_task_list_id_for_card(self, card_id: str) -> str | None:
        board = await self.get_board_context()
        included = board.get("included", {})
        lists = included.get("taskLists", [])
        card_lists = [tl for tl in lists if tl.get("cardId") == card_id]
        if not card_lists:
            return None
        card_lists.sort(key=lambda x: x.get("position") or 0)
        return card_lists[-1].get("id")
