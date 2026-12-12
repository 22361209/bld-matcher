from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from itertools import count
from pathlib import Path
from tempfile import NamedTemporaryFile


@contextmanager
def publish_contract_pdf(
    directory: Path,
    stem: str,
    *,
    render: Callable[[Path], None],
    is_registered: Callable[[Path], bool],
) -> Iterator[Path]:
    """Publish one finished PDF and retain its identity until the caller commits."""
    directory.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=directory, prefix=".contract-", suffix=".tmp", delete_on_close=False) as staging:
        staging.close()
        temporary = Path(staging.name)
        render(temporary)
        with temporary.open("rb") as stream:
            if stream.read(5) != b"%PDF-":
                raise ValueError("合同 PDF 生成不完整，请重新生成。")

        for number in count(1):
            name = f"{stem}.pdf" if number == 1 else f"{stem}_{number}.pdf"
            destination = directory / name
            if destination.exists() or is_registered(destination):
                continue
            try:
                # Atomic no-replace across workers, even if a rival just claimed this name.
                os.link(temporary, destination)
            except FileExistsError:
                continue
            try:
                yield destination
            except BaseException:
                if destination.exists() and destination.samefile(temporary):
                    destination.unlink(missing_ok=True)
                raise
            return
