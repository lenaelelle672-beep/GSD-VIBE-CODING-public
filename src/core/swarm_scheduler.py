from typing import Callable, Iterable, List, Set, TypeVar


T = TypeVar("T")


class FilePartitionScheduler:
    """将 Swarm assignment 分批：同批次内目标文件不得重叠。"""

    _UNKNOWN_SCOPE = "__workspace_unknown_scope__"

    def partition(self, items: Iterable[T], files_for: Callable[[T], Iterable[str]]) -> List[List[T]]:
        remaining = list(items)
        batches: List[List[T]] = []

        while remaining:
            current: List[T] = []
            used_files: Set[str] = set()
            next_round: List[T] = []

            for item in remaining:
                files = self._normalize_files(files_for(item))
                if self._can_share_batch(files, used_files):
                    current.append(item)
                    used_files |= files
                else:
                    next_round.append(item)

            if not current:
                # 理论上不会发生；保底避免异常数据导致死循环。
                current.append(next_round.pop(0))
            batches.append(current)
            remaining = next_round

        return batches

    def _normalize_files(self, files: Iterable[str]) -> Set[str]:
        normalized = {str(path).replace("\\", "/") for path in (files or []) if str(path).strip()}
        return normalized or {self._UNKNOWN_SCOPE}

    def _can_share_batch(self, files: Set[str], used_files: Set[str]) -> bool:
        if self._UNKNOWN_SCOPE in files and used_files:
            return False
        if self._UNKNOWN_SCOPE in used_files:
            return False
        return files.isdisjoint(used_files)
