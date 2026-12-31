# MiroFish setup, what is left

Installed: repo cloned, `npm run setup:all` done (backend venv on Python 3.12 via uv, frontend deps).
The frontend runs on port 3100 (strictPort, no auto open) so it never touches Armasu on 3000.

## Graph storage

`sb-pilot.py` sets `GRAPH_STORE=local` for each run. MiroFish stores graphs in
`backend/uploads/graphs.sqlite3` and extracts entities and relations with the
configured LLM. The local tier sends extraction to Ollama, so it does not need
Zep credentials or episode credits.

To use Zep Cloud instead, set `GRAPH_STORE=zep` in the shell before starting
MiroFish and provide `ZEP_API_KEY` in the env file. The pilot uses local storage
by default; set `GRAPH_STORE=zep` in the shell to override it.

## 1. Get a Zep key (only for Zep Cloud)

Sign up at https://app.getzep.com/ and create a project API key.

## 2. Create .env

The agent was not allowed to write `.env`, so run this once from the repo root. It copies your
existing `OPENROUTER_API_KEY` from the shell without printing it, then paste the Zep key into the file:

```sh
cd ~/Documents/GitHub/MiroFish
printf 'LLM_API_KEY=%s\nLLM_BASE_URL=https://openrouter.ai/api/v1\nLLM_MODEL_NAME=qwen/qwen-plus\nZEP_API_KEY=\nOASIS_DEFAULT_MAX_ROUNDS=10\n' "$OPENROUTER_API_KEY" > .env
chmod 600 .env
open -e .env   # paste the Zep key after ZEP_API_KEY=
```

No OpenRouter key in your shell? Make one at https://openrouter.ai/keys and put it after `LLM_API_KEY=`.

`.env` beats shell variables (it loads with override on), so an empty line in it blanks the value.
It is in `.gitignore`.

## 3. Start it

Two terminals:

```sh
cd ~/Documents/GitHub/MiroFish && npm run backend         # Flask on :5001
cd ~/Documents/GitHub/MiroFish/frontend && npm run dev    # UI on :3100
```

UI: http://localhost:3100

Avoid `npm run dev` at the root: it uses concurrently with --kill-others, so if one side dies the other goes too.

## 4. Headless run

With the backend up:

```sh
cd ~/Documents/GitHub/MiroFish
python3 sb-pilot.py --goal "How will students react to the new tuition policy?" \
  --out ~/Desktop/mirofish-report.md seed1.md seed2.pdf
```

Options: `--agents 20` (default), `--rounds 10` (default), `--timeout 3600` (seconds per stage),
`--base http://localhost:5001`. Seeds can be PDF, MD or TXT.

`--agents` is only a hint in the prompt. MiroFish has no agent cap in its API; it makes one agent
per entity it finds in the graph, so small seed files keep the run small. Seeds that only describe
the product give a few product agents; sb-pilot stops after prepare when it gets fewer than 5
agents, so add a seed file that lists people.

Local SQLite storage is the pilot default, so graph builds do not use Zep credits. To use Zep Cloud, set `GRAPH_STORE=zep` before starting the pilot; each graph build then uses Zep episode credits and requires a key.

`--tier auto` (default) picks the model from past runs in
`~/.claude/switchboard/mirofish/picks.jsonl`: the free OpenRouter model
(`nvidia/nemotron-3.5-super-vl:free`) or local Ollama (`qwen3-mirofish`), based
on recent speed and failures. When the free model builds a graph with nobody in it,
auto skips it for that project until 6 more free runs are recorded; `--tier free` still
runs it. A Gemini 429 over the per-minute quota waits as long as Gemini asks, up to 3 times
per request, so the report goes on. The local model is about 4 GB and uses 16k context.
Paid `qwen/qwen-plus` runs only for `--important "<why>"` while the OpenRouter
key has at least $1 left; `--tier paid` also requires `--important`. sb-pilot starts
its own backend and stops it after the run. It spreads short simulations over a
24-hour window and records a run with no agent activity after the seed as
`empty-sim`. While Switchboard Lab's Local models only switch is on (the default),
every run uses the local tier, `--important` spends nothing and `--tier free`,
`gemini` or `paid` exits with a note. Before loading Ollama it waits up to 15 min
while macOS reports memory pressure; when pressure stays or swap use exceeds 4 GB,
it runs anyway with one agent profile built at a time instead of stopping. Ollama
keeps one model loaded, so a local sim first waits in the Ollama queue that the kit's
jev.py keeps in `~/.claude/switchboard/ollama-queue` until no local Jev run (crowd-ab
included) holds another model, and prints that it is waiting; Jev runs wait for the
sim the same way. In auto
mode with Local only off, a busy Mac tries the free tier first. sb-pilot refuses to run
while a backend you started yourself holds `--base`, since that backend uses its
own model configuration.
