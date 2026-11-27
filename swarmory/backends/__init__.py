"""Box execution seam (definition / provider / consumer) shared by ProcessBox, ContainerBox, and ModalBox."""
from typing import Protocol


class BoxStartError(RuntimeError):
    pass


class Box(Protocol):
    kind: str
    sealed: bool

    def start(self, spec: dict) -> str: ...
    def live(self, tags: dict = None) -> list[dict]: ...
    def stop(self, box_id: str): ...
    def run(self, spec: dict, io_handler, timeout: float, max_bytes: int = 65536): ...


def validate_net(net):
    if net == "none":
        return "none"
    if isinstance(net, list) and net and all(
            isinstance(h, str) and h and "*" not in h and "/" not in h and " " not in h for h in net):
        return list(net)
    raise ValueError(f"fail-closed net policy rejected: {net!r}")


def make_box(box_kind: str) -> Box:
    if box_kind == "container":
        from swarmory.backends.local import ContainerBox
        return ContainerBox()
    if box_kind == "modal":
        from swarmory.backends.modal import ModalBox
        return ModalBox()
    from swarmory.backends.local import ProcessBox
    return ProcessBox()
