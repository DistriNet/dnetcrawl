# Dnetcrawl

A distributed web crawler framework built from plugins. Workers take commands
from a queue, visit a page with a browser, store the result and queue the pages
to visit next.

```
 queue --> worker --> seed generators --> engine --> store
   ^                                        |
   +------------- generators <--------------+
```

| Piece | Job | Included |
|---|---|---|
| Queue | Hands out commands, takes new ones | `LocalQueue`, `RabbitMQQueue` |
| Engine | Visits an entry, returns a `Result` | `cdp`, `selenium` |
| Browser | Starts the browser process | `chrome` |
| CDP script | Collects one thing during a visit | `GetCookies`, `GetRequests`, `TakeScreenshot`, `StoreHTML`, `GetTargets`, `DisableJS` |
| Seed generator | Turns a seed into the commands to visit | `UrlGenerator` |
| Generator | Makes new commands from a result | none |
| Store | Keeps results and files | `LocalFSStore`, `MongoDBStore` |

## Quickstart
You need Python 3.13+ and a Chrome binary.

```sh
pip install dnetcrawl
export BROWSER_EXECUTABLE=/path/to/chrome
```

```python
import asyncio
from pathlib import Path

# Importing a plugin's module registers it under its name.
import dnetcrawl.browsers.chrome
import dnetcrawl.generators.url
from dnetcrawl import Command, Entry, load_modules
from dnetcrawl.engines.cdp import scripts
from dnetcrawl.queues.local import LocalQueue
from dnetcrawl.stores.localfs import LocalFSStore
from dnetcrawl.worker import Worker, WorkerConfig, command_to_message

# Registers all the built-in CDP scripts.
load_modules(scripts, recursive=True)

config = WorkerConfig(
    # The engine that visits pages, with its own config.
    engine="cdp",
    engine_config={
        "browser": "chrome",
        "browser_options": {"headless": True},
        # What to collect on each visit, by script name and its config.
        "scripts": {"GetCookies": {}, "GetRequests": {}},
    },
    # Turns the seed "example.com" into "https://example.com".
    seed_generators={"UrlGenerator": {"protocols": ["https"]}},
    # Seconds the engine gets to start, visit and stop.
    engine_timeout=60,
)


async def main() -> None:
    # An in-memory queue, holding one seed to visit.
    queue = LocalQueue()
    await queue.publish([command_to_message(Command(Entry("example.com")))])

    # Visits commands until the queue is empty, and appends each result to
    # `results.jsonl`.
    store = LocalFSStore(Path("results.jsonl"))
    await Worker(config, queue, store).run()


asyncio.run(main())
```

This writes one line of JSON to `results.jsonl` per visit.

## Plugins
Engines, browsers, CDP scripts and generators are all plugins. Each kind has
a registry that maps names to classes, and the worker config picks plugins by
name:

```python
engine="cdp"
seed_generators={"UrlGenerator": {"protocols": ["https"]}}
```

The registry finds the class, parses the config into the plugin's config
class and creates it. An unknown name or a bad config raises a
`RegistryError`.

| Kind | Base class | Registry |
|---|---|---|
| Engine | `dnetcrawl.engines.Engine` | `engine_registry` |
| Browser | `dnetcrawl.browsers.Browser` | `browser_registry` |
| CDP script | `dnetcrawl.engines.cdp.CDPScript` | `script_registry` |
| Seed generator | `dnetcrawl.generators.SeedGenerator` | `seed_generator_registry` |
| Generator | `dnetcrawl.generators.Generator` | `generator_registry` |

Queues and stores aren't in the config. You pass them to `Worker` directly.

### Plugin config
The config of a plugin is a dataclass next to the plugin, and its field names
are the config keys. The defaults and comments there are the documentation.

| Plugin | Config |
|---|---|
| `cdp` engine | `CDPEngineOptions` in [engines/cdp/engine.py](dnetcrawl/engines/cdp/engine.py) |
| `chrome` browser | `ChromeOptions` in [browsers/chrome.py](dnetcrawl/browsers/chrome.py) |
| CDP scripts | the `*Config` class in [engines/cdp/scripts/](dnetcrawl/engines/cdp/scripts/) |
| Generators | the `*Config` class in [generators/](dnetcrawl/generators/) |
| Worker | `WorkerConfig` in [worker/config.py](dnetcrawl/worker/config.py) |

A plugin without a config class takes no config.

### Loading
A plugin registers itself when its module is imported. Importing
`dnetcrawl.engines.cdp` registers the engine. For the others, import the
module, or load a whole package like the quickstart does:

```python
load_modules(package, recursive=True)
```

It skips modules whose extra isn't installed.

### Extras
The default install only has what the core needs. The other parts need their
extra, and raise `MissingExtraError` without it:

```sh
pip install 'dnetcrawl[rabbitmq,mongodb]'
```

| Extra | For |
|---|---|
| `rabbitmq` | `RabbitMQQueue` |
| `mongodb` | `MongoDBStore` |
| `selenium` | the `selenium` engine |

### Writing your own
Subclass the base class, add `Configured[...]` if it takes a config, and
register it with the registry's decorator:

```python
import dataclasses

from dnetcrawl import Configured
from dnetcrawl.engines.cdp import CDPScript, script_registry


@dataclasses.dataclass
class GetTitleConfig:
    required: bool = False


@script_registry.register("GetTitle")
class GetTitle(CDPScript[str], Configured[GetTitleConfig]):
    ...  # start, stop and is_finished
```

After that, `"scripts": {"GetTitle": {"required": true}}` works. For
examples, see [DisableJS](dnetcrawl/engines/cdp/scripts/disable_js.py), a
small script, and [UrlGenerator](dnetcrawl/generators/url.py), a small seed
generator.

A script that raises `CDPScriptError` only fails itself. The error is stored
in its output.

## Results
A visit returns a `Result`. Get an output by the class that made it:

```python
cookies = result.get(GetCookies)
if cookies is None:
    ...  # The script didn't run.
elif cookies.data is None:
    ...  # It failed, see `cookies.error`.
elif not cookies.finished:
    ...  # It timed out, `data` may be partial.
```

Stores keep the engine's output as `engine` and a script's as
`script:<name>`. Files like screenshots are stored once, by hash, and the
result refers to them:

```json
{"name": "screenshot.png", "hash": "9f86d0..."}
```

## Logging
dnetcrawl uses the standard `logging` module and doesn't configure it:

```python
from dnetcrawl import setup_logging

setup_logging("json", level="INFO", levels={"dnetcrawl": "DEBUG"})
```

Use `"console"` for readable lines or `"json"` for one object per line. JSON
lines carry the command's context (`command_id`, `url`, `attempt`, ...).
Events like `engine.finished` and `command.failed` go to the
`dnetcrawl.events` logger. Plugins add their own with `add_event_fields` and
`emit_event` from `dnetcrawl.log.context`.

## Development
```sh
uv sync
uv run pytest
uv run ruff check .
uv run mypy .
uv run ty check
uv run lint-imports
```

Tests that need a real Chrome only run when `BROWSER_EXECUTABLE` is set.

## License
GPL-3.0-only, see [LICENSE](LICENSE).
