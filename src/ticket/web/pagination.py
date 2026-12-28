from dataclasses import dataclass

PER_PAGE = 50


@dataclass(frozen=True)
class Page:
    page: int
    total: int

    @property
    def pages(self) -> int:
        return max(1, -(-self.total // PER_PAGE))

    @property
    def offset(self) -> int:
        return (self.page - 1) * PER_PAGE

    @property
    def first(self) -> int:  # 1-based index of the first item shown
        return self.offset + 1 if self.total else 0

    @property
    def last(self) -> int:
        return min(self.page * PER_PAGE, self.total)
