"""Bản xem trước khi import TXT (design D2): giữ trong bộ nhớ, có hạn dùng.

Upload trên web không lưu ngay: file được giải mã và tách chương thành một draft; người dùng
chỉnh ranh giới rồi xác nhận mới tạo truyện. Draft mất khi server restart (một process).
"""

from __future__ import annotations

import secrets
import threading
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import PurePath

from ..domain import chapter_split
from ..domain.ports import SourceLoader
from .services import ImportResult, InvalidOperationError, LibraryService

DRAFT_TTL = timedelta(minutes=60)
MAX_DRAFTS = 3
MAX_LINES_PER_REQUEST = 500
MAX_SEARCH_LIMIT = 100


def _fold_search_text(text: str) -> str:
    """Chuẩn hóa NFC, casefold và bỏ dấu tiếng Việt (kể cả đ/Đ -> d) để tìm kiếm."""
    folded = unicodedata.normalize("NFC", text).casefold()
    nfd = unicodedata.normalize("NFD", folded)
    return "".join(
        "d" if ch == "đ" else ch
        for ch in nfd
        if unicodedata.category(ch) != "Mn"
    )


@dataclass(frozen=True)
class LineMatch:
    line: int
    text: str
    prev: str | None
    next: str | None


@dataclass(frozen=True)
class LineSearchResult:
    matches: list[LineMatch]
    total: int
    truncated: bool


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class DraftExpiredError(LookupError):
    """Draft không tồn tại, đã hết hạn, đã được lưu, hoặc server đã restart."""


@dataclass
class Draft:
    id: str
    filename: str
    text: str
    lines: list[str]
    detected_lang: str
    plan: chapter_split.SplitPlan
    keep_front_matter: bool | None = None  # None: lựa chọn mặc định
    novel_id: int | None = None  # có giá trị: draft cập nhật chương cho truyện này
    last_used: datetime = field(default_factory=_utcnow)

    @property
    def default_title(self) -> str:
        return PurePath(self.filename).stem or "Truyện mới"


class ImportDraftService:
    def __init__(self, library: LibraryService, loader: SourceLoader,
                 clock: Callable[[], datetime] = _utcnow, ttl: timedelta = DRAFT_TTL,
                 max_drafts: int = MAX_DRAFTS):
        self.library = library
        self.loader = loader
        self.clock = clock
        self.ttl = ttl
        self.max_drafts = max_drafts
        self._drafts: dict[str, Draft] = {}
        self._lock = threading.Lock()

    # --- nội bộ ---
    def _purge(self, now: datetime) -> None:
        for key in [k for k, d in self._drafts.items() if now - d.last_used > self.ttl]:
            del self._drafts[key]

    def _take(self, draft_id: str) -> Draft:
        now = self.clock()
        self._purge(now)
        d = self._drafts.get(draft_id)
        if d is None:
            raise DraftExpiredError("Bản xem trước đã hết hạn hoặc không còn, hãy upload lại file.")
        d.last_used = now
        return d

    # --- thao tác ---
    def create(self, filename: str, data: bytes, novel_id: int | None = None) -> Draft:
        """Giải mã và tách chương. `novel_id`: draft để cập nhật chương của truyện đó (spec
        `chapter-update`), truyện phải tồn tại."""
        if novel_id is not None:
            self.library.get_novel(novel_id)  # NotFoundError nếu không có
        text = self.loader.decode(data)
        if not text.strip():
            raise ValueError("File rỗng.")
        lines = chapter_split.split_lines(text)
        plan = chapter_split.plan(text)
        draft = Draft(secrets.token_urlsafe(16), filename, text, lines,
                      chapter_split.detect_language(text), plan, novel_id=novel_id,
                      last_used=self.clock())
        with self._lock:
            self._purge(draft.last_used)
            while len(self._drafts) >= self.max_drafts:
                oldest = min(self._drafts.values(), key=lambda d: d.last_used)
                del self._drafts[oldest.id]
            self._drafts[draft.id] = draft
        return draft

    def get(self, draft_id: str) -> Draft:
        with self._lock:
            return self._take(draft_id)

    def adjust(self, draft_id: str, boundaries: list[int],
               keep_front_matter: bool | None = None) -> Draft:
        """Áp tập ranh giới mới (số dòng) và lựa chọn phần mở đầu; tính lại chương + cảnh báo."""
        with self._lock:
            d = self._take(draft_id)
            d.plan = chapter_split.apply(d.text, boundaries, keep_front_matter)
            d.keep_front_matter = keep_front_matter
            return d

    def lines(self, draft_id: str, start: int, count: int) -> list[str]:
        """Một cửa sổ dòng của file (để chọn điểm tách); tối đa 500 dòng mỗi lần."""
        if start < 0 or count < 1:
            raise ValueError("start phải ≥ 0 và count phải ≥ 1.")
        with self._lock:
            d = self._take(draft_id)
            return d.lines[start:start + min(count, MAX_LINES_PER_REQUEST)]

    def search_lines(
        self,
        draft_id: str,
        query: str,
        start: int = 0,
        end: int | None = None,
        limit: int = 50,
    ) -> LineSearchResult:
        """Tìm dòng khớp `query` (không phân biệt hoa/thường và dấu tiếng Việt) trong `[start, end)`."""
        stripped = query.strip()
        if not stripped:
            raise ValueError("Từ khóa tìm kiếm không được để trống.")
        if start < 0:
            raise ValueError("start phải ≥ 0.")
        if limit < 1:
            raise ValueError("limit phải ≥ 1.")
        if end is not None and end < start:
            raise ValueError("end phải ≥ start.")

        capped_limit = min(limit, MAX_SEARCH_LIMIT)
        needle = _fold_search_text(stripped)

        with self._lock:
            d = self._take(draft_id)
            all_lines = d.lines

        actual_end = len(all_lines) if end is None else min(end, len(all_lines))
        matches: list[LineMatch] = []
        total = 0
        prev_non_empty: str | None = None

        for i in range(start, actual_end):
            line = all_lines[i]
            if not line.strip():
                continue
            if needle in _fold_search_text(line):
                total += 1
                if len(matches) < capped_limit:
                    nxt: str | None = None
                    for j in range(i + 1, actual_end):
                        if all_lines[j].strip():
                            nxt = all_lines[j]
                            break
                    matches.append(LineMatch(line=i, text=line, prev=prev_non_empty, next=nxt))
            prev_non_empty = line

        return LineSearchResult(
            matches=matches,
            total=total,
            truncated=total > len(matches),
        )

    def commit(self, draft_id: str, title: str | None, lang: str | None,
               boundaries: list[int], keep_front_matter: bool | None = None) -> ImportResult:
        """Tạo truyện từ ranh giới gửi kèm (không phụ thuộc thứ tự các lần chỉnh trước đó),
        rồi xóa draft. Lỗi khi lưu thì giữ draft để người dùng thử lại."""
        with self._lock:
            d = self._take(draft_id)
        if d.novel_id is not None:
            raise InvalidOperationError(
                "Bản xem trước này dùng để cập nhật chương của một truyện, không tạo truyện mới.")
        plan = chapter_split.apply(d.text, boundaries, keep_front_matter)
        result = self.library.import_text(d.text, (title or "").strip() or d.default_title,
                                          lang, plan)
        with self._lock:
            self._drafts.pop(draft_id, None)
        return result

    def discard(self, draft_id: str) -> None:
        with self._lock:
            self._drafts.pop(draft_id, None)
