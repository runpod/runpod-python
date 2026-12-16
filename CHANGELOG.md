# Changelog

## Unreleased

### Features

* Apps expose `NetworkVolume` and `GlobalVolume` resources with explicit path-keyed mounts, lazy create-if-missing provisioning, and execution-bound filesystem access. Global volumes use GraphQL for lookup and creation.
* Deployed Flash calls use endpoint or pod runtime credentials. Release requires deployed support from [RunPod#6686](https://github.com/runpod/RunPod/pull/6686), [ai-api#1176](https://github.com/runpod/ai-api/pull/1176), and [sdk-runtime#4](https://github.com/runpod-workers/sdk-runtime/pull/4).

### Breaking Changes

* Native `@app.api` routes validate paths and signatures during class decoration. Invalid declarations raise immediately during module import and prevent worker startup. GET handlers take only `self`. POST, PUT, PATCH, and DELETE handlers take `self` and at most one required positional JSON-object body. Its annotation can be omitted, `dict`, `typing.Dict`, `Any`, `dict[str, Any]`, or `typing.Dict[str, Any]`. Migrate routes that need path parameters, query parameters, or body schemas to a zero-argument `@app.api` factory returning a FastAPI app.
* Production endpoint environment variables reserve `RUNPOD_API_KEY` and runtime identity fields. Workers authenticate Flash calls with platform-issued runtime credentials; application credentials must use non-reserved environment names.
* Deployed workers can invoke Flash resources only within their own app and environment, including through `Queue`, `Api`, and `Task` stubs. Local clients use account credentials subject to their permissions.
* Remote queues, tasks, and JSON API calls require finite JSON-compatible arguments and results in local, dev, and deployed execution. Dev workers receive source separately from the JSON argument contract. Explicit `.local()` calls run Python directly.

### Bug Fixes

* [BREAKING] `rp login` asks you to paste the API key shown in the console after approval. It no longer collects the key by polling the auth request, and it fails fast without an interactive terminal.
* Task calls support indefinite execution with bounded interruption cleanup. Failed deletion retains the pod ID for recovery.
* Network volume creation intersects catalog storage support with every sharing resource's hardware stock and datacenter constraints. Unsupported explicit pins fail before creation; existing volumes retain their authoritative IDs and datacenters.
* Global volume attachments require GPU compute for tasks and endpoints.
* Deployment artifacts apply project ignore rules and mandatory secret-file exclusions while preserving vendored dependency assets.
* Synchronous calls wait across polling timeouts on Python 3.10 and propagate operation timeouts.

## [2.5.1](https://github.com/runpod/runpod-python/compare/v2.5.0...v2.5.1) (2026-12-16)


### Bug Fixes

* **apps:** drop stale bytecode on rescan under Python 3.15 ([#779](https://github.com/runpod/runpod-python/issues/779)) ([a3d8a91](https://github.com/runpod/runpod-python/commit/a3d8a91cf6e1a6a6f6ee68113856f8d186942d07))
* depend on fastapi and uvicorn instead of fastapi[all] ([#771](https://github.com/runpod/runpod-python/issues/771)) ([722198f](https://github.com/runpod/runpod-python/commit/722198f2527500a7b9f379e18ab5d6b7edd7fe7b))


### Performance Improvements

* **apps:** share one aiohttp session per event loop ([#776](https://github.com/runpod/runpod-python/issues/776)) ([81383bd](https://github.com/runpod/runpod-python/commit/81383bdafd7860754e171a5754fdb9a8075d1532))
* **cli:** load command groups and paramiko lazily ([#774](https://github.com/runpod/runpod-python/issues/774)) ([3cc3145](https://github.com/runpod/runpod-python/commit/3cc314556af0e62ca1a2487bd6e0225ee916585e))
* **serverless:** defer heavy imports until first use ([#772](https://github.com/runpod/runpod-python/issues/772)) ([7a88d4b](https://github.com/runpod/runpod-python/commit/7a88d4b14ce46b329b7fa3c9149030afd91baa56))

## [2.5.0](https://github.com/runpod/runpod-python/compare/v2.4.1...v2.5.0) (2026-12-11)


### Features

* **cli:** manage templates and inspect accounts and datacenters ([#802](https://github.com/runpod/runpod-python/issues/802)) ([602b931](https://github.com/runpod/runpod-python/commit/602b9311da470133688fc52aeec45521591f9966))
* **cli:** upload, download, list and delete files on global volumes ([#814](https://github.com/runpod/runpod-python/issues/814)) ([13476a9](https://github.com/runpod/runpod-python/commit/13476a9f83142bb9ea2a2657bf1af5432d9a5148))
* drop Python 3.10, require 3.11 or newer ([#769](https://github.com/runpod/runpod-python/issues/769)) ([5a1dfad](https://github.com/runpod/runpod-python/commit/5a1dfada46851dc9c07cfff109daa9cfbc85fce1))


### Bug Fixes

* **apps:** accept endpoint volume mounts from Windows ([#793](https://github.com/runpod/runpod-python/issues/793)) ([a9d0d46](https://github.com/runpod/runpod-python/commit/a9d0d4628f8ba7e2af2dccec4d8c1616a1ea646b))
* **apps:** give each dev session its own template names ([#683](https://github.com/runpod/runpod-python/issues/683)) ([98c90bd](https://github.com/runpod/runpod-python/commit/98c90bd626c4b372875e205ffdea022ce3970977))
* **apps:** install dependencies declared in pyproject.toml ([#794](https://github.com/runpod/runpod-python/issues/794)) ([c03a818](https://github.com/runpod/runpod-python/commit/c03a81889fbcda511301a50e36ad49760e7048c3))
* **apps:** let task jobs wait and cancel synchronously ([#795](https://github.com/runpod/runpod-python/issues/795)) ([0418a62](https://github.com/runpod/runpod-python/commit/0418a62c27c1ca5b96b97b0e4e0cbb55014d7c1b))
* **apps:** roll back endpoint changes when deployment fails ([#724](https://github.com/runpod/runpod-python/issues/724)) ([1093488](https://github.com/runpod/runpod-python/commit/1093488b6531a31f68bbea1b805b66c59b07bb75))
* **apps:** stop exposing unsupported schedule decorators ([#796](https://github.com/runpod/runpod-python/issues/796)) ([991c86b](https://github.com/runpod/runpod-python/commit/991c86b2c83003a400ee50560de5e500367293f2))
* **cli:** suggest rp login when dev credentials are missing ([#797](https://github.com/runpod/runpod-python/issues/797)) ([0311c1f](https://github.com/runpod/runpod-python/commit/0311c1fbeeb7b2c3244aac6091a27b7fe63463be))
* keep opentelemetry-api below 1.46 for fastapi ([#806](https://github.com/runpod/runpod-python/issues/806)) ([c0b3c6a](https://github.com/runpod/runpod-python/commit/c0b3c6ae92225ed3e5ca3f9260e110811e5b9103))
* **serverless:** run jobs that arrive without an input ([#801](https://github.com/runpod/runpod-python/issues/801)) ([7033cf3](https://github.com/runpod/runpod-python/commit/7033cf3d6725ef02825527ca6509a8e540749e45))
* **serverless:** stop the heartbeat process when its worker dies ([#807](https://github.com/runpod/runpod-python/issues/807)) ([cb8dde2](https://github.com/runpod/runpod-python/commit/cb8dde216ae590df03b77f9418bd1f1abced3923))


### Performance Improvements

* **api:** reuse one connection for management API calls ([#775](https://github.com/runpod/runpod-python/issues/775)) ([2f024fc](https://github.com/runpod/runpod-python/commit/2f024fcba0a7a4fc8634be4e943c18358d30a71f))
* **apps:** import aiohttp and yarl on first request ([#773](https://github.com/runpod/runpod-python/issues/773)) ([4f51af5](https://github.com/runpod/runpod-python/commit/4f51af54c593f94240e229b8f934a1eb39bf9b85))

## [2.4.1](https://github.com/runpod/runpod-python/compare/v2.4.0...v2.4.1) (2026-12-01)


### Bug Fixes

* **apps:** close the async generator when a sync stream stops early ([#767](https://github.com/runpod/runpod-python/issues/767)) ([833779f](https://github.com/runpod/runpod-python/commit/833779fc41f9dc8f20deb4daa3f70488c3a6fc05))
* **apps:** fail fast on unknown job id for cancel, retry and stream ([#766](https://github.com/runpod/runpod-python/issues/766)) ([e878b7b](https://github.com/runpod/runpod-python/commit/e878b7b2fc16aa5edea6db1b00bff1e5c731398b))
* **apps:** validate all volume placements before provisioning ([#738](https://github.com/runpod/runpod-python/issues/738)) ([ddd8972](https://github.com/runpod/runpod-python/commit/ddd8972f8a8170c13619ade2a14476ba03ddfb55))
* **apps:** wait for cleanup when interrupted mid-schedule ([#788](https://github.com/runpod/runpod-python/issues/788)) ([4dceeb2](https://github.com/runpod/runpod-python/commit/4dceeb2d54b174e7ed840f393b3ae27920ee3c1b))
* **cli:** pin pod SSH host keys and quote remote paths ([#758](https://github.com/runpod/runpod-python/issues/758)) ([09bcfe2](https://github.com/runpod/runpod-python/commit/09bcfe29277af23a7c7fdc4e9cb3f2f1fb4202d5))
* **endpoint:** fix timeout, cancel, retry and input bugs in clients ([#762](https://github.com/runpod/runpod-python/issues/762)) ([f4d7992](https://github.com/runpod/runpod-python/commit/f4d7992051410817666b8923d9cbdacca7e859f3))
* **serverless:** clean() removes downloaded files from the jobs dir ([#764](https://github.com/runpod/runpod-python/issues/764)) ([726106f](https://github.com/runpod/runpod-python/commit/726106f7157b59ef74af8ea1ddabfb227d5c57fa))
* **serverless:** fix S3 transfer config, fail loudly without boto3 ([#763](https://github.com/runpod/runpod-python/issues/763)) ([3c4f14b](https://github.com/runpod/runpod-python/commit/3c4f14b65445c1621fa74d212576867f0f7f38cd))
* **serverless:** fork the heartbeat process on Linux ([#756](https://github.com/runpod/runpod-python/issues/756)) ([e33b90b](https://github.com/runpod/runpod-python/commit/e33b90b3f70c66054cac8383b481781b05e93566))
* **serverless:** limit zip size and member count on download ([#757](https://github.com/runpod/runpod-python/issues/757)) ([a0195f0](https://github.com/runpod/runpod-python/commit/a0195f0df00e5664a1652d3d7db2ebc96824592f))
* **serverless:** make return size tip log and measure serialized size ([#760](https://github.com/runpod/runpod-python/issues/760)) ([bf7112d](https://github.com/runpod/runpod-python/commit/bf7112dc6c2a03b4bd83426a7d2c7405cc956379))
* **serverless:** make VolumeCache manifest and extract crash-safe ([#765](https://github.com/runpod/runpod-python/issues/765)) ([d69fbaf](https://github.com/runpod/runpod-python/commit/d69fbafd1a06e85743960a0bbe90ae314bd5d7bc))
* **serverless:** refresh the worker after a stopped job ([#754](https://github.com/runpod/runpod-python/issues/754)) ([d3585ad](https://github.com/runpod/runpod-python/commit/d3585adf6845375f9694883796fd74db29408519))
* **serverless:** retry result upload on connection errors ([#759](https://github.com/runpod/runpod-python/issues/759)) ([0212f28](https://github.com/runpod/runpod-python/commit/0212f2820f8e4c8956117a8ff35b797844331adc))
* **serverless:** run one uvicorn worker for realtime concurrency &gt; 1 ([#761](https://github.com/runpod/runpod-python/issues/761)) ([be7cfaa](https://github.com/runpod/runpod-python/commit/be7cfaad15434f48c0b3fa6d958bafdd26f85ffd))

## [2.4.0](https://github.com/runpod/runpod-python/compare/v2.3.0...v2.4.0) (2026-11-20)


### Features

* **cli:** manage and clean up volumes across storage types ([#741](https://github.com/runpod/runpod-python/issues/741)) ([02bd8a7](https://github.com/runpod/runpod-python/commit/02bd8a725ede91f08a474f94b9b6fa7145ac93fc))


### Bug Fixes

* **apps:** default GPU resources to CUDA 12.8 hosts ([#743](https://github.com/runpod/runpod-python/issues/743)) ([7349d7b](https://github.com/runpod/runpod-python/commit/7349d7b8c5f3c655c76133a02877e5d46ed17674))
* **apps:** match A40 shorthand to the A40 device ([#737](https://github.com/runpod/runpod-python/issues/737)) ([35615c5](https://github.com/runpod/runpod-python/commit/35615c52fcbb03cff2ace1e18312acc67347d57c))
* **apps:** preserve virtualenv dependencies during discovery rescans ([#740](https://github.com/runpod/runpod-python/issues/740)) ([dd92f6e](https://github.com/runpod/runpod-python/commit/dd92f6ebf79e1c8ce66d252a1d485b17b268910b))
* **apps:** reject unschedulable cpu5 datacenter pins ([#739](https://github.com/runpod/runpod-python/issues/739)) ([c0a0708](https://github.com/runpod/runpod-python/commit/c0a0708766ddb9b883d545e89f958249f996b9d3))
* **apps:** user secrets (e.g. HF_TOKEN) are written in plain text into the uploaded build manifest ([#698](https://github.com/runpod/runpod-python/issues/698)) ([574f867](https://github.com/runpod/runpod-python/commit/574f867048ba237099bd75a502259e74a6abb0f8))
* **apps:** wait for queue jobs with longer execution timeouts ([#742](https://github.com/runpod/runpod-python/issues/742)) ([0600624](https://github.com/runpod/runpod-python/commit/060062459babc996bffcfae70cc14285b4a50633))
* bootstrap custom runtimes from GitHub release assets ([#706](https://github.com/runpod/runpod-python/issues/706)) ([2b5b76c](https://github.com/runpod/runpod-python/commit/2b5b76c6aa52f5547db33a5c3aca77b034264c4e))


### Performance Improvements

* **serverless:** take the next job while a result uploads ([#726](https://github.com/runpod/runpod-python/issues/726)) ([fc1753a](https://github.com/runpod/runpod-python/commit/fc1753a97ad11451daf8cd70263f1af8352f4118))

## [2.3.0](https://github.com/runpod/runpod-python/compare/v2.2.1...v2.3.0) (2026-11-17)


### Features

* **serverless:** log VolumeCache hydrate range retries ([#709](https://github.com/runpod/runpod-python/issues/709)) ([ed053b2](https://github.com/runpod/runpod-python/commit/ed053b290b5c88925a69e9fbee488442e3fa72b5))


### Bug Fixes

* **apps:** allow sync SDK calls in async entrypoints ([#720](https://github.com/runpod/runpod-python/issues/720)) ([cea3c2a](https://github.com/runpod/runpod-python/commit/cea3c2a414fe1ee4887f6fca824711e31fa48a17))
* **apps:** deploy every function when an App is split across files ([#710](https://github.com/runpod/runpod-python/issues/710)) ([b71bd96](https://github.com/runpod/runpod-python/commit/b71bd9661bd4f01da01ff1bcaddee2d35427c4b9))
* **apps:** fail builds with conflicting dependency pins ([#716](https://github.com/runpod/runpod-python/issues/716)) ([64e35a3](https://github.com/runpod/runpod-python/commit/64e35a3365e9093c69a9344c3ed7b1d3a8a4c232))
* **apps:** identify jobs in status lookup errors ([#712](https://github.com/runpod/runpod-python/issues/712)) ([517701c](https://github.com/runpod/runpod-python/commit/517701c962cc26ff92b29f858af68a6d34e471cd))
* **apps:** include sanitized response details in HTTP errors ([#719](https://github.com/runpod/runpod-python/issues/719)) ([fd16b99](https://github.com/runpod/runpod-python/commit/fd16b99fb59a593105dc3ff1b428fd5e616370be))
* **apps:** reject classes in queue and task decorators ([#715](https://github.com/runpod/runpod-python/issues/715)) ([34c21f7](https://github.com/runpod/runpod-python/commit/34c21f7b9fab068eb2f165020ab0a52cf93c4f0c))
* **apps:** reject unsupported native API route parameters ([#713](https://github.com/runpod/runpod-python/issues/713)) ([2d9471b](https://github.com/runpod/runpod-python/commit/2d9471b0eb89ea066aa9d6cd12cb0693ec133716))
* **apps:** tag HTTP traffic with apps user agent ([#707](https://github.com/runpod/runpod-python/issues/707)) ([59e3c2d](https://github.com/runpod/runpod-python/commit/59e3c2d6673d8ada29c9037eb44443af1dc39251))
* **cli:** tolerate unencodable characters in redirected output ([#723](https://github.com/runpod/runpod-python/issues/723)) ([8714afe](https://github.com/runpod/runpod-python/commit/8714afee4cc1d475210dae10292ad8cbd6c3aef4))


### Performance Improvements

* **apps:** vendor fastapi without the [standard] extra ([#727](https://github.com/runpod/runpod-python/issues/727)) ([6d284e4](https://github.com/runpod/runpod-python/commit/6d284e4f547132e6d8218041bbfead8be67f74bd))
* **serverless:** 8x64 MiB VolumeCache hydrate ([#691](https://github.com/runpod/runpod-python/issues/691)) ([5013bc5](https://github.com/runpod/runpod-python/commit/5013bc5a55774502a66785c84ef77dcf3276ddad))


### Documentation

* **readme:** make the top-level README sample runnable and safe ([#695](https://github.com/runpod/runpod-python/issues/695)) ([7b16c38](https://github.com/runpod/runpod-python/commit/7b16c38b9c0ae340dfb464198b2808bf8bb68803))

## [2.2.1](https://github.com/runpod/runpod-python/compare/v2.2.0...v2.2.1) (2026-11-10)


### Bug Fixes

* **apps:** a `runpod` pin in `dependencies=[...]` silently produces a mixed install on workers ([#700](https://github.com/runpod/runpod-python/issues/700)) ([16a0280](https://github.com/runpod/runpod-python/commit/16a0280085f7d3fee2f75ba1aa946a50d34ac854))
* **apps:** give new deployed endpoints unique template names ([#696](https://github.com/runpod/runpod-python/issues/696)) ([c930098](https://github.com/runpod/runpod-python/commit/c930098a02540e327a695a855b49026c73508c14))
* **cli:** make agent login a two-step flow ([#711](https://github.com/runpod/runpod-python/issues/711)) ([cbf681b](https://github.com/runpod/runpod-python/commit/cbf681b3c5cd4b3a42964472fe19aa1c5f100221))
* **endpoint:** Endpoint.run_sync drops the error of a FAILED job ([#699](https://github.com/runpod/runpod-python/issues/699)) ([05a77b3](https://github.com/runpod/runpod-python/commit/05a77b3370fec18f6ba2f6201dbd8b585ee22260))
* **version:** report the imported tree's version ([#708](https://github.com/runpod/runpod-python/issues/708)) ([13dfbe5](https://github.com/runpod/runpod-python/commit/13dfbe57ad36fbe8cb53a2d788cab88951f437e9))


### Documentation

* **examples:** fix broken and stale examples under examples/ ([#694](https://github.com/runpod/runpod-python/issues/694)) ([18d5fee](https://github.com/runpod/runpod-python/commit/18d5fee7a0612f800decb00d57d05fe439ca2f2c))

## [2.2.0](https://github.com/runpod/runpod-python/compare/v2.1.0...v2.2.0) (2026-11-09)


### Features

* invoke deployed flash tasks with runtime credentials (SEC-375 CON-1833) ([#644](https://github.com/runpod/runpod-python/issues/644)) ([367f174](https://github.com/runpod/runpod-python/commit/367f174ef14cc7fcf909a3b26413c3f2d38cbd9b))
* make console, proxy, and endpoint hosts configurable ([#684](https://github.com/runpod/runpod-python/issues/684)) ([b9583f7](https://github.com/runpod/runpod-python/commit/b9583f7c0a02e6c0cbb9598538393fc239d88852))
* resumable network volume upload and download ([#655](https://github.com/runpod/runpod-python/issues/655)) ([a677ee9](https://github.com/runpod/runpod-python/commit/a677ee9f08f21da5a29cc126ed63032fc1063365))


### Bug Fixes

* **apps:** accept datacenter ids outside the built-in list ([#690](https://github.com/runpod/runpod-python/issues/690)) ([dbc251a](https://github.com/runpod/runpod-python/commit/dbc251ac8ba87ed4cc53f71010bc8c87dba1c77d))
* **serverless:** stop taking jobs after a per-job refresh_worker (SLS-900) ([#663](https://github.com/runpod/runpod-python/issues/663)) ([8ca9d9b](https://github.com/runpod/runpod-python/commit/8ca9d9bcfdc0ad1792e899cdef49a4fd172fbb13))


### Documentation

* rename getting_Started.md to getting_started.md ([#697](https://github.com/runpod/runpod-python/issues/697)) ([fbcabcd](https://github.com/runpod/runpod-python/commit/fbcabcd73889783d8e03b6261154891f13b0d9d6))

## [2.1.0](https://github.com/runpod/runpod-python/compare/v2.0.0...v2.1.0) (2026-11-03)


### Features

* rp login prompts for the api key instead of polling ([#675](https://github.com/runpod/runpod-python/issues/675)) ([2217b6d](https://github.com/runpod/runpod-python/commit/2217b6d15a0554e2652506068f438d740392ad37))


### Bug Fixes

* coordinate REST API rate limits and bound retries ([#618](https://github.com/runpod/runpod-python/issues/618)) ([d6ce9a8](https://github.com/runpod/runpod-python/commit/d6ce9a8c572ac117f0641846f45dadaa40954e57))
* require https for documented cli installation ([#674](https://github.com/runpod/runpod-python/issues/674)) ([946afb4](https://github.com/runpod/runpod-python/commit/946afb4ea45ac526c81106783faeac73caf17ee6))

## [2.1.0](https://github.com/runpod/runpod-python/compare/v2.0.0...v2.1.0) (2026-10-28)


### Features

* add rp catalog for gpu and cpu pricing and stock ([#637](https://github.com/runpod/runpod-python/issues/637)) ([9540b8a](https://github.com/runpod/runpod-python/commit/9540b8afff98b83e33146c4c0c03d6fa07157f62))
* add rp endpoint command group ([#640](https://github.com/runpod/runpod-python/issues/640)) ([be3f76b](https://github.com/runpod/runpod-python/commit/be3f76b4ade25eb62fcce41ffcd0d50088f8ef31))
* add rp pod lifecycle commands ([#639](https://github.com/runpod/runpod-python/issues/639)) ([eeffe2a](https://github.com/runpod/runpod-python/commit/eeffe2ae4651eab0fb4250580457d002882cfe7f))
* add rp volume commands for network and global volumes ([#638](https://github.com/runpod/runpod-python/issues/638)) ([598cb88](https://github.com/runpod/runpod-python/commit/598cb88b2eb00497916a8fa6117064c898d3d884))


### Bug Fixes

* **apps:** bind volume mounts from RUNPOD_MOUNTS when the runtime did not ([#626](https://github.com/runpod/runpod-python/issues/626)) ([fc4a6c7](https://github.com/runpod/runpod-python/commit/fc4a6c73c3915625d65df63416db835d0b927b8f))
* **apps:** keep transitive torch out of GPU artifacts ([#623](https://github.com/runpod/runpod-python/issues/623)) ([25515f0](https://github.com/runpod/runpod-python/commit/25515f02a2e3ea36035c856e564106ccb8760b7f))
* **apps:** pin requested gpu devices instead of their whole pool ([#624](https://github.com/runpod/runpod-python/issues/624)) ([432c55b](https://github.com/runpod/runpod-python/commit/432c55b8a24b5bccbe37955392f9e1a72bad475e))
* **cli:** delete dev endpoints when rp flash dev is stopped by a signal ([#625](https://github.com/runpod/runpod-python/issues/625)) ([f866ec3](https://github.com/runpod/runpod-python/commit/f866ec3d2117b697a2534286509674657f37511f))
* **deps:** pin certifi to &gt;=2026.10.19 for emSign bundle remediation (GHSA-6q48-6c7w-9gw2) ([#659](https://github.com/runpod/runpod-python/issues/659)) ([714a565](https://github.com/runpod/runpod-python/commit/714a565514bae7dd2b6ca355b52e8e76d70d1102))


### Performance Improvements

* **serverless:** range-parallel VolumeCache hydrate ([#621](https://github.com/runpod/runpod-python/issues/621)) ([29704a4](https://github.com/runpod/runpod-python/commit/29704a49ab591eaca9a83d7d2eef935d9d787eb2))
* **serverless:** take a full batch once drained ([#646](https://github.com/runpod/runpod-python/issues/646)) ([397c37d](https://github.com/runpod/runpod-python/commit/397c37d3d2a04aaa2eb3c8a83cdc359e230bcb6e))

## [1.12.0](https://github.com/runpod/runpod-python/compare/v1.11.0...v1.12.0) (2026-08-10)


### Features

* **serverless:** network-volume warm cache (VolumeCache) with adaptive transport ([#538](https://github.com/runpod/runpod-python/issues/538)) ([7aee321](https://github.com/runpod/runpod-python/commit/7aee321583c479d45c1a88607d3f73a273dbbf1c))
* SLS-389: add batch ID to log messages ([#562](https://github.com/runpod/runpod-python/issues/562)) ([799479f](https://github.com/runpod/runpod-python/commit/799479f6adb5e399ce0d9eb999f1faf8053f8654))


### Bug Fixes

* **serverless:** block SSRF in job-input downloads ([#533](https://github.com/runpod/runpod-python/issues/533)) ([b510d2a](https://github.com/runpod/runpod-python/commit/b510d2a989e6ce17c7316c333697754da6d99f5e))

## [1.11.0](https://github.com/runpod/runpod-python/compare/v1.10.1...v1.11.0) (2026-07-21)


### Features

* **serverless:** report fitness failure to host before force-exit ([#537](https://github.com/runpod/runpod-python/issues/537)) ([f95aef8](https://github.com/runpod/runpod-python/commit/f95aef892f673875f2cc9801e440486c40b1bc48))


### Bug Fixes

* **serverless:** force-kill worker on fitness check failure ([#536](https://github.com/runpod/runpod-python/issues/536)) ([08e07cb](https://github.com/runpod/runpod-python/commit/08e07cb5dded275b1bab0451940433fe2a1c8244))

## [1.10.1](https://github.com/runpod/runpod-python/compare/v1.10.0...v1.10.1) (2026-07-08)


### Bug Fixes

* stop funneling all jobs to one worker (JobsProgress shared state) ([#517](https://github.com/runpod/runpod-python/issues/517)) ([6c2cd64](https://github.com/runpod/runpod-python/commit/6c2cd64bb8efa2dd1c5294946ab809ba1d25f29b))

## [1.10.0](https://github.com/runpod/runpod-python/compare/v1.9.1...v1.10.0) (2026-06-24)


### Features

* add agent source tracking to user-agent header ([#508](https://github.com/runpod/runpod-python/issues/508)) ([92239c8](https://github.com/runpod/runpod-python/commit/92239c817a64dada82b578e3447c1b4015afef9a))
* add per-job stop capability to serverless worker ([#510](https://github.com/runpod/runpod-python/issues/510)) ([21c4786](https://github.com/runpod/runpod-python/commit/21c4786847bd2e5fd2ca6d15f85737203a3044a1))
* detect all coding agents in user-agent, not just Claude Code ([#519](https://github.com/runpod/runpod-python/issues/519)) ([d14c67c](https://github.com/runpod/runpod-python/commit/d14c67c4e82963e61396b58a11dfd7046abbdde0))
* support Python 3.10-3.14, drop EOL 3.8/3.9 ([#512](https://github.com/runpod/runpod-python/issues/512)) ([8e9d94e](https://github.com/runpod/runpod-python/commit/8e9d94e69105859c159e70fa9ae6bbf094297a2e))


### Bug Fixes

* **deps:** bump cryptography floor to &gt;=48.0.1 for OpenSSL fix ([#516](https://github.com/runpod/runpod-python/issues/516)) ([18c6841](https://github.com/runpod/runpod-python/commit/18c6841f77388e9f48f0b82d14e32bc6a0e26f7c)), closes [#511](https://github.com/runpod/runpod-python/issues/511)

## [1.9.1](https://github.com/runpod/runpod-python/compare/v1.9.0...v1.9.1) (2026-05-05)


### Bug Fixes

* fix config credential updates preserving profiles ([#474](https://github.com/runpod/runpod-python/issues/474)) ([7272cd7](https://github.com/runpod/runpod-python/commit/7272cd770fe243a95f3b42bbf1083a014a079835))
* poll for jobs while tasks are running ([#473](https://github.com/runpod/runpod-python/issues/473)) ([13e25e7](https://github.com/runpod/runpod-python/commit/13e25e7c1b2beb0878b51fea2dc7a38c5d20b704))


### Documentation

* **serverless:** document missing fitness-check env vars ([#497](https://github.com/runpod/runpod-python/issues/497)) ([a786a89](https://github.com/runpod/runpod-python/commit/a786a892747160447ccc189402d3e866d60cf4b5))

## [1.9.0](https://github.com/runpod/runpod-python/compare/v1.8.2...v1.9.0) (2026-04-08)


### Features

* **fitness:** comprehensive system fitness checks for worker startup validation ([#472](https://github.com/runpod/runpod-python/issues/472)) ([781ed27](https://github.com/runpod/runpod-python/commit/781ed27cd0ad4c778e6ed1f19c2cf48569a023ab))


### Bug Fixes

* **e2e:** increase workerMax from 1 to 3 for provisioned endpoints ([#490](https://github.com/runpod/runpod-python/issues/490)) ([93dbe40](https://github.com/runpod/runpod-python/commit/93dbe405e920b3b9a7779196b6d22f241c305efd))
* **test:** update flashBootType assertion to match enum value ([#491](https://github.com/runpod/runpod-python/issues/491)) ([16a9b41](https://github.com/runpod/runpod-python/commit/16a9b41627601b8a886dbd8605a2353fae4f8c4f))

## [1.8.2](https://github.com/runpod/runpod-python/compare/v1.8.1...v1.8.2) (2026-03-24)


### Bug Fixes

* **config:** handle corrupted config.toml in credential functions ([#481](https://github.com/runpod/runpod-python/issues/481)) ([9894894](https://github.com/runpod/runpod-python/commit/9894894ee2022e7db0777c9dd24c23208e52f90c))
* use flashBootType instead of appending -fb ([#484](https://github.com/runpod/runpod-python/issues/484)) ([7938936](https://github.com/runpod/runpod-python/commit/7938936158c351d6e00caebbf4242e085f7565ae))

## [1.8.1](https://github.com/runpod/runpod-python/compare/v1.8.0...v1.8.1) (2025-11-19)


### Bug Fixes

* prevent PyPI local version rejection ([#468](https://github.com/runpod/runpod-python/issues/468)) ([c3cd473](https://github.com/runpod/runpod-python/commit/c3cd4730f6faf93fe2b454f1c18c884b3d41afb9))

## [1.8.0](https://github.com/runpod/runpod-python/compare/v1.7.13...v1.8.0) (2025-11-13)


### Features

* add manual workflow dispatch for PyPI publishing ([05b2d72](https://github.com/runpod/runpod-python/commit/05b2d720f725390cddbf1aebfcbbe1c5385827e7))


### Bug Fixes

* pypi package verification ([95015dc](https://github.com/runpod/runpod-python/commit/95015dcdcfefaeec1f52c7f39e5c15d3ddcdfab1))
* PyPI publishing issues ([6992b10](https://github.com/runpod/runpod-python/commit/6992b102977924dc00bd847681ab94f559942576))


### Performance Improvements

* **serverless:** lazy-load boto3, fastapi, and pydantic to reduce cold start time ([#466](https://github.com/runpod/runpod-python/issues/466)) ([cc05a5b](https://github.com/runpod/runpod-python/commit/cc05a5bec7a81fd809b3a40c73e47f4316de1de4))

## [1.7.13](https://github.com/runpod/runpod-python/compare/1.7.12...v1.7.13) (2025-07-17)

### Bug Fixes

* allowedCudaVersions is treated as float without the quotes ([#431](https://github.com/runpod/runpod-python/issues/431)) ([b2bf0ce](https://github.com/runpod/runpod-python/commit/b2bf0ce68c38d5a6ade1365634aa83266d882ece))
* label creation permission ([#445](https://github.com/runpod/runpod-python/issues/445)) ([0ca6da2](https://github.com/runpod/runpod-python/commit/0ca6da29919a1274567f5bd1d4c6cae56bc5c47e))
* No module named 'fcntl' ([#434](https://github.com/runpod/runpod-python/issues/434)) ([88d2e4a](https://github.com/runpod/runpod-python/commit/88d2e4a2edc366ead08039691e43f1ebeeae843b))
* proper public exports by __all__ ([#437](https://github.com/runpod/runpod-python/issues/437)) ([0a52c70](https://github.com/runpod/runpod-python/commit/0a52c70868685ee633ebfef160ab5d914dc79369))

---

## Release 1.7.12 (2024-06-16)

### Fixed

- Resolved multiprocess local development issue.

---

## Release 1.7.11 (2024-06-12)

### Added

- Added sync function for workspace copying.

### Changed

- README.md name update.
- Dependency updates.

### Fixed

- Fixed ping failures.

---

## Release 1.7.10 (2024-05-28)

### Fixed

- Corrected CUDA versions typing.
- Improved Content-Disposition parsing.
- Dependency updates.

---

## Release 1.7.9 (2024-04-09)

### Added

- CPU Pod Creation support.

### Changed

- Retired sls-core.
- Improved exception handling.

---

## Release 1.7.8 (2024-04-05)

### Added

- Added allowed CUDA versions parameter.
- Improved async job streaming.

### Changed

- Enhanced error handling for Serverless workers.
- Updated GraphQL API key authorization.

---

## Release 1.7.7 (2024-12-10)

### Added

- Added utility function for model-cache paths.

### Changed

- Dependency updates.

### Fixed

- Fixed streamed error handling.

---

## Release 1.7.6 (2024-12-05)

### Fixed

- Resolved JobScaler request failures.
- Improved input validation.

---

## Release 1.7.5 (2024-11-20)

### Fixed

- Addressed race conditions in job queue.

---

## Release 1.7.4 (2024-10-24)

### Added

- Added minimum network speed parameters for pod creation.

### Fixed

- Fixed long-running jobs crash.

---

## Release 1.7.3 (2024-10-15)

### Fixed

- Performance improvements and bug fixes.

---

## Release 1.7.2 (2024-10-07)

### Fixed

- Additional stability improvements.

---

## Release 1.7.1 (2024-09-26)

### Fixed

- Bug fixes and improvements.

---

## Release 1.7.0 (2024-08-07)

### Added

- Major version release with new features.

### Changed

- Breaking changes and improvements.

---

## Release 1.6.3 (2/14/24)

### Fixed

- Bug fixes and stability improvements.

---

## Change Log

## Release 1.6.2 (2/12/24)

### Fixed

- Reorder FastAPI endpoints for clarity.
- Truncate long logs to avoid overloading the server.

---

## Release 1.6.1 (2/11/24)

### Added

- User-Agent for better analytics tracking.
- Expose the ability to create container auth.
- Emulate webhooks for local testing when using `rp_serve_api` flag.

### Changed

- Updated aiohttp from 3.9.2 to 3.9.3
- [BREAKING] rename `registry_auth` to `registry_auth_id` for clarity.
- Added additional details to the FastAPI page.

---

## Release 1.6.0 (1/29/24)

### Fixed

- Rust Serverless Core Passing all tests.
- GitHub Action and Python package updates
- Changelog date typo

---

## Release 1.5.3 (1/25/24)

### Added

- Expose cuda selection when creating a pod.
- Expose `flashboot` when creating a new endpoint.
- Expose bucket name for rp_upload.
- Exposed `containerRegistryAuthId` for template creation.

### Fixed

- ReadMe typo *start_pod* -> *resume_pod*

---

## Release 1.5.2 (1/16/24)

### Fixed

- Edge case when using Runpod Serverless Core that return `None` for function output.
- Missing Job ID for logging.
- Concurrency modifier not adhering to the maximum concurrency.
- Improved in progress job tracking and counting.

### Added

- Expanded Runpod Serverless Core testing.

---

## Release 1.5.1 (1/11/24)

### Fixed

- Prevent stream from hanging on the final output.
- Allow `GET` method for `stream` test endpoint.
- Updated async runner for endpoint API calls.

### Changed

- Updated sls-core to `0.0.2`

---

## Release 1.5.0 (12/28/23)

### Added

- Optional serverless core implementation, use with environment variable `RUNPOD_USE_CORE=True` or `RUNPOD_CORE_PATH=/path/to/core.so`

### Changed

- Reduced *await asyncio.sleep* calls to 0 to reduce execution time.

---

## Release 1.4.2 (12/14/23)

### Fixed

- Added defaults for optional parameters in `rp_fastapi` to be compatible with pydantic.

## Release 1.4.1 (12/13/23)

### Added

- Local test API server includes simulated endpoints that mimic the behavior of `run`, `runsync`, `stream`, and `status`.
- Internal job tracker can be used to track job inputs.

---

## Release 1.4.0 (12/4/23)

### Changed

- [BREAKING] concurrency is now handled by `concurrency_modifier` which is a user provided function that takes in the current concurrency and returns the new concurrency. This allows for more complex concurrency logic to be implemented by the user.
- Updated the `colorama` requirement version to `>= 0.2.5, < 0.4.5`

### Added

- Streaming support for calling endpoints.

---

## Release 1.3.8 (12/1/23)

### Added

- Stream support for calling endpoints.

---

## Release 1.3.7 (11/29/23)

### Fixed

- Catch timeouts when checking for available jobs.

### Changed

- Updated and pinned aiohttp to 3.9.1

---

## Release 1.3.6 (11/23/23)

## Fixed

- Restrict version of `aiohttp` to 3.8.6 to avoid breaking changes in 3.9.0

---

## Release 1.3.5 (11/23/23)

### Fixed

- Robust `get_job` error handling
- `project.toml` now includes required dependencies

---

## Release 1.3.4 (11/14/23)

### Changed

- Logs are now JSON formatted
- Exposed logging `job_id` now `request_id`

### Added

- `get_endpoints` exposed to return all endpoints for a given user

---

## Release 1.3.3 (11/8/23)

### Added

- Method of creating logs with job id.

### Fixed

- Reduced polling when checking for job completion.
- Removed print statements for endpoint calls.
- Serverless progress updates no longer restricted to only strings.

## Changed

- Removed `pillow` dependency.
- Removed `python-dotenv` dependency.
- Removed `setuptools_scm` from required dependencies.

---

## Release 1.3.2 (11/3/23)

### Changed

- Removed `setup.cfg` and moved all configuration to `setup.py`
- [BETA] Clean exit CLI when ctl+c is pressed.

---

## Release 1.3.1 (10/30/23)

### Added

- `test_output` can be passed in as an arg to compare the results of `test_input`
- Generator/Streaming handlers supported with local testing
- [BETA] CLI DevEx functionality to create development projects.

---

## Release 1.3.0 (10/12/23)

### Changed

- Backwards compatibility with Python >= 3.8
- Consolidated install dependencies to `requirements.txt`

### Fixed

- Corrected helper link for rp_uploads, closes issue #169

---

## Release 1.2.6 (10/6/23)

### Changed

- Force `urllib3` logging to `WARNING` level to avoid spamming the console if global logging level is set to `DEBUG`.

---

## Release 1.2.5 (10/5/23)

### Fixed

- Handler called twice.
- Default container disk size removed if template is provided when creating a new pod.

---

## ~~Release (Patch) 1.2.3 (10/4/23)~~ Replaced by 1.2.5

### Fixed

- Job outputs that were not dictionaries, bool, or str were swallowed by the serverless worker. This has been fixed.

---

## ~~Release 1.2.2 (10/4/23)~~ Replaced by 1.2.5

### Added

- User queries and mutations are now available in the python API wrapper.
- `start_ssh` added with default `True` when creating new pods.
- `network_volume_id` can now be passed in when creating new pods, correct data center is automatically selected.
- `template_id` can now be passed in when creating new pods.

### Changed

- Dependencies updated to latest versions.
- Reduced circular imports for version reference.
- `support_public_ip` is not default to `True` when creating new pods.

### Fixed

- Reduce pool_connections for ping requests to 10.
- Double timeout for ping requests.

---

## Release 1.2.1 (9/22/23)

### Added

- Version reported when an error is returned in serverless.
- Log level can be set with `RUNPOD_LOG_LEVEL` environment variable.
- SIGTERM handler initialized when starting serverless worker to avoid hung workers.
- Progress update method exposed `runpod.serverless.progress_update` can be called with the job object and string.

### Fixed

- Region is included when using S3 storage via rp_upload, automatically filled in for Amazon S3 buckets and Digital Ocean Spaces.

---

## Release 1.2.0 (8/29/23)

### Added

- Command Line Interface (CLI)
- Can generate a credentials file from the CLI to store your API key.
- `get_gpu` now supports `gpu_quantity` as a parameter.

### Changed

- Minimized the use of pytests in favor of unittests.
- Re-named `api_wrapper` to `api` for consistency.
- `aiohttp_retry` packaged replaced `rp_retry.py` implementation.

### Fixed

- Serverless bug that would not remove task if it failed to submit the results.
- Added missing `get_pod`
- Remove extra print statement when making API calls.
