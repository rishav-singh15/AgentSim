"""Three ways to pick the next case from the same generator.

*Random* resamples every field. *Swarm* first switches off a random subset of the optional
features for a slice of the budget. *Adaptive* keeps cases that behaved in a new way and
mutates the choices that generated them (feedback-guided, FEST-inspired; not a replication
of FEST). All three share one compiler, one set of domains and one start-up prefix, and
none of them ever sees a verdict.
"""

from __future__ import annotations

from fractions import Fraction
from typing import Any

from agentsim.runtime.randomness import Stream
from agentsim.search.features import FAMILIES, Features, distance
from agentsim.search.mutate import mutate
from agentsim.world.compiler import EPISODES, FEATURE_PARAMS, MAX_EPISODES

Genome = dict[str, Any]
Catalog = dict[str, dict[str, Any]]

#: Offsets worth trying around a named instant, in microseconds: nothing, one tick, one
#: sample at 48 and 24 kHz, then 1, 10 and 20 ms.
NEAR = (0, 1, -1, 21, -21, 42, -42, 1_000, -1_000, 10_000, -10_000, 20_000, -20_000)

MASKS = 8
CORPUS_LIMIT = 128
FRESH_PERCENT = 20


def sample_value(domain: dict[str, Any], draw: Stream) -> int | str:
    kind = domain["kind"]
    if kind == "choice":
        value: int | str = draw.choice(domain["values"])
        return value
    low, high = domain["low"], domain["high"]
    if kind == "range":
        return int(low + domain["step"] * draw.below((high - low) // domain["step"] + 1))
    if draw.chance(1, 2):
        return draw.between(low, high)
    near = sorted({m + d for m in domain["marks"] for d in NEAR if low <= m + d <= high})
    return int(draw.choice(near))


def limit_episodes(features: list[str], draw: Stream) -> list[str]:
    """Drop randomly chosen episodes until the per-case cap is met."""
    kept = sorted(features)
    while sum(f in EPISODES for f in kept) > MAX_EPISODES:
        episodes = [f for f in kept if f in EPISODES]
        kept.remove(draw.choice(episodes))
    return kept


def sample_genome(spec: dict[str, Any], draw: Stream, mask: frozenset[str] | None = None) -> Genome:
    """Independent draws for every field. A mask can only take optional features away."""
    features = [f for f in spec["features"] if draw.chance(1, 2)]
    if mask is not None:
        features = [f for f in features if f in mask]
    features = limit_episodes(features, draw)
    params = {name: sample_value(domain, draw) for name, domain in spec["params"].items()}
    for feature in features:
        params |= {name: sample_value(domain, draw) for name, domain in FEATURE_PARAMS[feature].items()}
    seed = "".join(f"{draw.below(1 << 32):08x}" for _ in range(4))
    return {"scenario": spec["id"], "params": params, "features": features, "ties": [], "tie_seed": seed}


def startup(templates: list[str], catalog: Catalog, seed: int, block: int, lane: str, stratum: str) -> list[Genome]:
    """The same first cases for every policy: one per template."""
    return [sample_genome(catalog[t], Stream(seed, "startup", block, lane, stratum, t)) for t in templates]


class Policy:
    """One campaign cell. Holds private history that nothing else can read."""

    name = "random"

    def __init__(self, templates: list[str], catalog: Catalog, seed: int, block: int, lane: str, stratum: str) -> None:
        self.templates = templates
        self.catalog = catalog
        self.draw = Stream(seed, "policy", self.name, block, lane, stratum)

    def propose(self, spent_ns: int) -> Genome:
        return sample_genome(self.catalog[self.draw.choice(self.templates)], self.draw)

    def learn(self, genome: Genome, ties: list[int], features: Features, progress: Fraction, cost_ns: int) -> None:
        """Called after every valid case. The baselines ignore it."""


class RandomPolicy(Policy):
    name = "random"


class SwarmPolicy(Policy):
    name = "swarm"

    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        optional = sorted({f for t in self.templates for f in self.catalog[t]["features"]})
        masks: list[frozenset[str]] = []
        reachable = 1 << len(optional)
        attempts = 0
        while len(masks) < min(MASKS, reachable) and attempts < 200:
            attempts += 1
            mask = frozenset(f for f in optional if self.draw.chance(1, 2))
            if mask not in masks:
                masks.append(mask)
        self.masks = masks
        self.spent = [0] * len(masks)
        self._current = 0

    def propose(self, spent_ns: int) -> Genome:
        # Equal processor time per mask, not equal numbers of cases.
        self._current = min(range(len(self.masks)), key=lambda i: (self.spent[i], i))
        template = self.draw.choice(self.templates)
        return sample_genome(self.catalog[template], self.draw, self.masks[self._current])

    def learn(self, genome: Genome, ties: list[int], features: Features, progress: Fraction, cost_ns: int) -> None:
        self.spent[self._current] += cost_ns


class _Kept:
    __slots__ = ("children", "features", "genome", "order", "score", "ties")

    def __init__(self, genome: Genome, ties: list[int], features: Features, score: Fraction, order: int) -> None:
        self.genome = genome
        self.ties = ties
        self.features = features
        self.score = score
        self.children = 0
        self.order = order

    def weight(self) -> Fraction:
        return self.score / (1 + self.children)


class AdaptivePolicy(Policy):
    name = "adaptive"
    #: Switches for the ablation; the full policy has them all on.
    use_novelty = True
    use_weights = True
    use_progress = True
    families: tuple[str, ...] = FAMILIES

    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        self.corpus: list[_Kept] = []
        self.seen: dict[str, set[Any]] = {f: set() for f in FAMILIES}
        self.best: dict[str, Fraction] = {}
        self._order = 0
        self.suppressed = 0

    def propose(self, spent_ns: int) -> Genome:
        if not self.corpus or self.draw.chance(FRESH_PERCENT, 100):
            return super().propose(spent_ns)
        if self.use_weights:
            weights = [max(1, int(k.weight() * 1_000_000)) for k in self.corpus]
            parent = self.corpus[self.draw.weighted(weights)]
        else:
            parent = self.draw.choice(self.corpus)
        parent.children += 1
        child = mutate(parent.genome, parent.ties, self.catalog[parent.genome["scenario"]], self.draw)
        return child if child is not None else super().propose(spent_ns)

    def learn(self, genome: Genome, ties: list[int], features: Features, progress: Fraction, cost_ns: int) -> None:
        nearest = min((distance(features, k.features, self.families) for k in self.corpus), default=Fraction(1))
        fresh = {f: features[f] - self.seen[f] for f in self.families}
        novelty = sum((Fraction(len(fresh[f]), max(1, len(features[f]))) for f in self.families), Fraction(0)) / len(
            self.families
        )
        goal = genome["scenario"]
        better = progress > self.best.get(goal, Fraction(-1))
        keep = not self.use_novelty or any(fresh.values()) or nearest > 0 or better
        for family in FAMILIES:
            self.seen[family] |= features[family]
        self.best[goal] = max(progress, self.best.get(goal, Fraction(0)))
        if not keep:
            self.suppressed += 1
            return
        share = progress if self.use_progress else Fraction(1)
        score = (Fraction(1, 20) + nearest / 2 + novelty / 2) * (Fraction(1, 4) + share * Fraction(3, 4))
        self._order += 1
        self.corpus.append(_Kept(genome, ties, features, score, self._order))
        if len(self.corpus) > CORPUS_LIMIT:
            self._evict()

    def _evict(self) -> None:
        """Remove the least promising entry, but never a template's only representative."""
        count: dict[str, int] = {}
        for k in self.corpus:
            count[k.genome["scenario"]] = count.get(k.genome["scenario"], 0) + 1
        victims = [k for k in self.corpus if count[k.genome["scenario"]] > 1]
        if victims:
            self.corpus.remove(min(victims, key=lambda k: (k.weight(), k.order)))


class UniformParent(AdaptivePolicy):
    name = "uniform-parent"
    use_weights = False


class NoTiming(AdaptivePolicy):
    name = "no-timing"
    families = ("transition", "order", "cross")


class FlatProgress(AdaptivePolicy):
    name = "flat-progress"
    use_progress = False


class NoNovelty(AdaptivePolicy):
    name = "no-novelty"
    use_novelty = False
    use_weights = False


POLICIES: dict[str, type[Policy]] = {
    p.name: p for p in (RandomPolicy, SwarmPolicy, AdaptivePolicy, UniformParent, NoTiming, FlatProgress, NoNovelty)
}
