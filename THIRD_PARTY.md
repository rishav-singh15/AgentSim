# Third-party software and material

This repository contains only original code, configuration, text and generated data. Nothing below is included in it. Package versions are in `uv.lock` and `demo/requirements.txt`.

## The bridge under test

`meetstream-ai/meetstream-agent` at `f6a2f9426764c1ea5308818ac59e9b9148362044`, copyright its authors. **No licence was found**, so it is neither included nor redistributed. It is fetched by the user from its own repository, together with the packages its lock file names.

## Installed by the user when setting up

| Package | Role | Licence |
|---|---|---|
| pydantic | contracts and schemas | MIT |
| numpy, scipy | statistics | BSD-3-Clause |
| pytest | tests | MIT |
| hypothesis | generated tests | MPL-2.0 |
| ruff, mypy | checks | MIT |
| hatchling | building | MIT |
| streamlit | demo | Apache-2.0 |
| altair | charts in the demo | BSD-3-Clause |
| playwright | browser check of the demo, optional | Apache-2.0 |

Dependencies of these packages carry their own licences; `uv tree` lists them.

## Audio, images, names

All audio is computed from integers by `src/agentsim/world/pcm.py`. No recordings, voices, fonts, icons or logos are included. Participant names in scenarios are invented.

"MeetStream" and "OpenAI" are names of their owners and are used only to say what was tested. This project is independent. It is not endorsed by, or affiliated with, either company.
