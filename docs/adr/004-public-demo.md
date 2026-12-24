# 4. The demo only shows recordings

**Decision.** The public app reads a small set of reviewed, sanitised recordings. It runs no bridge, takes no uploads and needs no keys.

**Why.** Running the bridge would mean shipping or fetching code whose licence is unclear, and accepting input that decides what gets executed. A viewer needs neither to see what happened.

**Alternatives.** Running cases on demand is more fun, and makes the hosting account responsible for whatever is run. A static page would be simpler still, but would lose stepping through time.

**Consequences.** Only recorded combinations can be selected; others are switched off, not approximated. Thresholds can be changed because re-scoring needs only the recorded times, and the app says when a verdict was computed in the browser session instead of recorded.

**Going back.** The data files are plain JSON with checksums, so another front end can use them.
