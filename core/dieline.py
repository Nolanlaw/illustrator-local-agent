"""Resolve explicit dye-line protections across UUID aliases and group ancestry."""

from core.prepress_model import SceneSnapshot, Spot, selector_key


def spot_key(name: str) -> str:
    # Match the ASCII folding in Illustrator's ES3 host for ordinary spot names.
    return name.strip().lower()


class DielineProtections:
    def __init__(self, scene: SceneSnapshot | None):
        items = scene.items if scene else []
        self.items = {key: item for item in items for key in item.keys}
        self.spots = {spot_key(name) for name in scene.protected_spots} if scene else set()
        self.explicit = {selector_key(ref) for ref in scene.protected_items} if scene else set()
        self.locked = set(self.explicit)
        self.ancestors = {}
        for item in items:
            if item.dieline_locked or any(key in self.explicit for key in item.keys) or any(
                isinstance(paint, Spot) and spot_key(paint.name) in self.spots for paint in (item.fill, item.stroke)
            ):
                self.locked.update(item.keys)
            if item.parent is not None:
                self.ancestors[item.keys[0]] = self.items[selector_key(item.parent)].keys[0]

    def blocks(self, key: tuple[str, str]) -> bool:
        item = self.items.get(key)
        if item is None:
            return key in self.locked
        item_key = item.keys[0]
        return any(self._is_ancestor(protected.keys[0], item_key) or
                   self._is_ancestor(item_key, protected.keys[0])
                   for lock in self.locked if (protected := self.items.get(lock)) is not None)

    def _is_ancestor(self, ancestor: tuple[str, str], item: tuple[str, str]) -> bool:
        while item != ancestor and item in self.ancestors:
            item = self.ancestors[item]
        return item == ancestor
