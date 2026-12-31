# open-webui

Disposable Arch package candidate for Open WebUI 0.14.3-2 and the fresh household
native-RAG boundary.

The recipe carries the 0.14.3
sources, private Python lock, offline dependency closures, and patches
0001–0017.

This candidate is not approved for production activation or publication. A
successful source verification or build is only a package gate;
[Acceptance-deploy the Open WebUI household candidate set](https://github.com/nisavid/arch-pkgs/issues/89)
still requires the one integrated trial set against the exact composed runtime
and the live-validated Lemonade provider. The dated measurement boundary
remains in
[`docs/maintainers/open-webui-household-envelope.md`](../../docs/maintainers/open-webui-household-envelope.md).

The [2026-10-26 administrator-bootstrap validation](../../docs/maintainers/open-webui-admin-bootstrap-validation-2026-10-26.md)
records a successful offline build, whole-archive inspection, and full packaged
application checks for 0.11.4-4, not for this version. These scoped checks do
not replace the integrated acceptance and promotion gates above.

## Packaged Boundary

- Open WebUI serves only on `/run/open-webui/open-webui.sock`. Members of the
  dedicated `open-webui-proxy` group can reach the socket: the tailnet sidecar
  (`open-webui-tailnet.service`) for the tailnet-only production route, and
  Caddy for a possible later route through a local TLS terminator. Neither
  joins the Open WebUI data group.
- The package builds the exact 0.14.3 source archive, seeds and verifies the 61
  release-authored Pyodide files from the exact release wheel, runs `npm ci`
  from a verified npm cache, and installs a hash-locked private server
  closure. Both closure archives are immutable
  `makepkg` sources and both installers run in offline mode.
- The ML and native scientific stack remains pacman-owned. The package verifies
  that none of the 20 externalized provider distributions or their top-level
  import roots appears in the installed private server closure under
  `/opt/open-webui/lib/python3.14/site-packages`. The bundled browser-side
  Pyodide wheels are a separate WebAssembly runtime, not server providers or a
  security boundary.
- The package leaves out upstream's `datasets` dependency and replaces it with
  nothing, so the local `transformers` text-to-speech engine is unavailable.
  External text-to-speech engines are unaffected. `datasets` 4.0.0 needs
  `multiprocess` below 0.70.17, which has no Python 3.14 build. Open WebUI
  imports `datasets` only in `load_speech_pipeline`, which also downloads its
  model and voices by Hugging Face name, and the packaged unit denies that
  network access. The 0.11.4 package left `datasets` out too.
- Qdrant is the only vector store. The package leaves out upstream's `chromadb`
  and the 20 distributions that only `chromadb` needs. The launcher exits with
  status 78 and a message unless `VECTOR_DB` is exactly `qdrant`, which the
  packaged defaults set; upstream's own default is `chroma`.
- The package uses no `orjson`, whether or not the system has one. A private
  `sitecustomize` module makes `import orjson` raise a `ModuleNotFoundError` in
  the service's Python processes, which import nothing from the service
  account's user site-packages or working directory. The
  administrator-commissioning and session-epoch helpers do the same for
  themselves and run with the standard library only. Qdrant's client then
  parses responses with `pydantic_core`.
- The package does not support installing the Python requirements that a tool or
  function names. Leave `ENABLE_PIP_INSTALL_FRONTMATTER_REQUIREMENTS` off, as
  packaged.
- The package leaves out the command-line programs that its private Python
  distributions carry.
- Programs that call tools, code actions in automations, and the sandbox for
  custom tools are not supported. The package does not include the `monty`
  program they need, and turning them on gives an error.
- Native RAG uses the five Qdrant collections under `open-webui-rag-v1`, an
  external reranker, and hybrid search. The packaged defaults select the
  external reranker engine, a 30-second reranker timeout, and hybrid search,
  because the reranker gate qualifies only an external reranker with a finite
  timeout and rejects non-hybrid document retrieval. Reranker qualification is
  mandatory for document RAG; ordinary chat remains available when that
  provider is unhealthy. The model provider, the models, and the zembed
  query/document prefixes come from the
  [household profile](#household-profile), not the packaged defaults.
- The packaged defaults disable both the Ollama and the OpenAI-compatible
  APIs, so a fresh instance without a profile has no model peer, not even the
  default Ollama or `api.openai.com` one. Open WebUI copies these values, and
  the other persistent settings such as `RAG_RERANKING_MODEL`, into its
  database the first time an instance starts. After that, the stored values
  win over both environment files, so a later edit to a persistent setting in
  either file, or a package update, does not change it on an existing
  instance; change those in the admin UI, or start from a fresh data
  directory. `RAG_EMBEDDING_QUERY_PREFIX` and `RAG_EMBEDDING_CONTENT_PREFIX`
  are also persistent settings. The first start on a version that stores them,
  including 0.14.3, copies both from the environment into the database; after
  that, the stored values win, and later edits in the profile change nothing.
  If that first start runs without the prefixes in the environment, the
  database holds empty prefixes, and adding them to the profile later changes
  nothing. An administrator must then set them in Open WebUI before anything
  is embedded. View or change the prefixes in the admin settings under
  Documents, in the Embedding section, under Advanced ("Query Prefix" and
  "Content Prefix"); see [zembed Prefixes](#zembed-prefixes) for how to set
  the zembed ones. Do not change the prefixes once documents are embedded.
  Keep the profile in place for the life of the instance, including across
  upgrades and restores. Open WebUI reads the embedding and reranking API keys
  only from the environment, never from the database, and the profile is where
  they are set; the same holds for `CORS_ALLOW_ORIGIN` when set there.
- Open WebUI stores no secret for its model connections while the profile's
  `OPENAI_API_KEYS` is empty; a key set there becomes a persistent setting in
  its database. The package keeps the embedding and reranking API-key settings
  (`EMBEDDING_OPENAI_API_KEY`, `EMBEDDING_OLLAMA_API_KEY`,
  `EMBEDDING_AZURE_OPENAI_API_KEY`, and `EXTERNAL_RERANKER_API_KEY`; leave the
  legacy `RAG_*` key names unset) out of persistent configuration, out of
  configuration and retrieval API responses, and out of the document settings
  form.
- If an existing database holds any of these four settings in its `config`
  table, copy each value to its variable above in
  `/etc/open-webui/household.env` before the first start on this version,
  because every start deletes the rows for these four settings from the
  `config` table. If the profile uses a legacy `RAG_*` key name, move its value
  to the new name. Then run `sudo systemctl restart open-webui.service`.
- On a new instance, the packaged defaults give every model the text of the
  files attached to a chat, through `DEFAULT_MODEL_METADATA`. An instance whose
  database was first created without that setting keeps its stored value. There,
  an administrator turns on "Preload files" in the admin settings, under
  Models, Model Defaults, Model Capabilities, and saves. A model whose own
  settings turn file context off gets tools for its files instead, and the gate
  covers those tools. Context compaction is off in this package. If it is
  turned on, such a model may need to be told again about a file from an
  earlier message.
- Qualification runs at service start and when an administrator saves the
  document settings. If the reranker does not qualify on a save, the settings
  are stored and the save answers with HTTP 503. After any runtime reranker
  fault, document RAG stays closed (the authenticated
  `/api/v1/retrieval/health` probe returns 503) until one of those requalifies
  it; once the provider is healthy again, restart `open-webui.service`.
- Passages that a document search returns reach a model only when the qualified
  reranker scored them. A file that the user attaches to a chat is one the user
  asked for, so it can go whole. The gate covers knowledge bases, folder
  files, anything attached to a model or folder as knowledge, and the files,
  text, and links attached to a chat. What it allows depends on its state:

  | Gate | Attached files that fit | Attached files that do not fit | Folder, knowledge-base, and model-knowledge files | Document search routes, and tools that read documents |
  | --- | --- | --- | --- | --- |
  | Qualified | sent whole | searched and reranked | searched and reranked, unless set to the whole document | allowed; search results are reranked |
  | Closed | sent whole, when every attached file fits | refused | refused | refused |
  | A global mode is on | refused | refused | refused | refused |

  The global modes are full context, the embedding-and-retrieval bypass, hybrid
  search turned off, and a reranking engine other than `external`. They stay
  refused even when the reranker is qualified. Any stored value of the first two
  that is not empty, zero, or false counts as on. The tools that open a
  document by name or match exact text (`view_file`, `grep_*_files`,
  `kb_exec`, and `manage_artifact`) run only while the gate is qualified. The
  reranker scores search results, so it does not score what these tools return.
- A chat with a refused item is refused with the gate's 503 detail, whole, and
  gets no answer from the model: a direct API request gets HTTP 503, and a
  browser chat, whose request returns at once, shows the detail as the reply's
  error. With Open WebUI's legacy function calling, a tool or image generation
  may already have run before the refusal, and what it did stays done, such as
  a result saved on a connected computer. A refused builtin tool returns the
  same detail as a tool error before it reads anything. The gate wraps every
  builtin tool where Open WebUI builds its tool list, which chats,
  automations, and the MCP route share, and a builtin tool that the package
  does not list is always refused. Ordinary chat works in every state.
- Notes, chats, and canvases that a user attaches or reaches through their
  tools stay outside the gate, and so do memories, images, and audio and video
  that the model takes as they are. A note attached as knowledge to the chat's
  model or folder is a document: while the gate is closed, `manage_note`
  refuses it and `search_notes` leaves it out. In any other chat, that note is
  a personal note.
- Attached files fit while their running total, in the order of attachment, is
  at most one third of the model's context-compaction token threshold
  (`compact_token_threshold` in the model's parameters or in the default model
  parameters, or else the global threshold, 80,000 by default). Each file goes
  whole or is searched; none is cut. Attached text that does not fit and has no
  stored collection cannot be searched: it goes whole while the gate is
  qualified, and is refused while it is closed. An attached file with no text,
  such as a video that the model cannot take, adds nothing to the chat and does
  not cause a refusal. A file whose text could not be read is refused while the
  gate is closed. A file switched to the whole document always goes whole, and
  counts. The files that count as attached are the ones in the server's record
  of a saved chat, or in the request of a temporary chat.
  - Open WebUI does not measure the threshold: an administrator declares it.
    Declare one for each model whose context window differs from 80,000 tokens,
    above all for a smaller one. A call that names no model gets the global
    threshold.
  - The count uses the tokenizer that Open WebUI uses to split documents, so
    for a model with another tokenizer it is an estimate. The package includes
    the data for the default encoding, `cl100k_base`. For any other encoding, an
    operator places its data in `/var/lib/open-webui/cache/tiktoken`, and until
    then the service counts each UTF-8 byte as one token, so fewer files go
    whole.
  - Context compaction stays off. If it is turned on, Open WebUI caps the same
    threshold at its own limit, and the gate does not.
- In a coding-agent chat, the files you attached to the chat are copied whole
  to the connected computer that the chat uses. Files that Open WebUI adds by
  itself, from a folder, the model's knowledge, or a web search, are not
  copied. Only your own files can be copied. If an attached file belongs to
  someone else, or if you attached a knowledge base, folder, note, or another
  chat, the turn stops with an error. If you attach a web page or a YouTube
  link, the coding agent does not receive it, and no error says so. The copy
  does not wait for the reranker, and the size limit for whole files does not
  apply to it. The gate governs what leaves Open WebUI's document store. It
  does not govern what is already on a connected computer, such as a file
  uploaded straight to it, a file copied there earlier, or a tool result saved
  there.
- When a search of any collection fails, such as on a failed embedding, a
  failed Qdrant search, or a failed prefetch of the collection for hybrid
  search, the request fails with the same 503 detail instead of falling back
  to a vector search without the reranker or treating the collection as empty.
  The gate stays qualified and the health probe stays 200, so the next request
  retries; the journal records the cause. A collection that the vector store
  reports missing is still skipped
  ([#98](https://github.com/nisavid/arch-pkgs/issues/98)). The builtin
  `query_*_files` tools return the detail as a tool error instead of failing
  the chat.
- When a search leaves no candidates to rerank, the reranker is not called and
  the search returns nothing; the gate stays qualified. No unscored search result
  reaches chat, and closing the gate on an empty knowledge base would only
  cause an outage.
- Before service start, an operator with Qdrant administrative authority must
  precreate the exact 2560-dimensional cosine collections
  `open-webui-rag-v1_memories`, `open-webui-rag-v1_knowledge`,
  `open-webui-rag-v1_files`, `open-webui-rag-v1_web-search`, and
  `open-webui-rag-v1_hash-based`, together with their required payload indexes.
  Open WebUI receives only the generation-scoped `prw` credential and cannot
  create or reset collections.
- Application state and writable static files live under `/var/lib/open-webui`.
  The root-only forward session epoch lives separately under
  `/var/lib/open-webui-session-epoch` and is outside application snapshots and
  rollback state.
- `ENABLE_PLUGINS=true` is upstream's master switch for three settings.
  `ENABLE_TOOL_SERVERS=true` turns on tool servers and machines;
  `ENABLE_TOOLS=false` and `ENABLE_FUNCTIONS=false` turn off custom tools and
  custom functions, including filters and actions.
  Open WebUI reads all four from the environment at every start, not from its
  database. The unit's network limit applies to the service's own connections
  to tool servers and machines.
- The packaged service does not support local machines. Use Tether, a machine
  address, or SSH instead. `ENABLE_RUNTIMES=false` is set in the packaged
  defaults.
- Through its machine connection, a connected computer can call only Open
  WebUI's tool endpoint, `/api/v1/mcp`, on a new instance. It acts there for the
  person who is using it through Open WebUI, which gives it Open WebUI's
  built-in tools and the MCP connections that person may use. Other tool
  servers are available there only during a coding-agent turn whose chat has
  them selected. Open Terminal's `owui tools` command works there; its other
  `owui` commands, such as `owui files`, are refused (checked against Open
  Terminal 0.19.4).

  If several people use a computer that was added by address or over SSH, leave
  the "Open WebUI Access" switch in that computer's settings off, which is the
  default. The switch turns this machine connection on, and Open Terminal does
  not isolate people who share a computer (see its own `SECURITY.md`).

  A computer added by address or over SSH whose "Open WebUI Access" switch is
  on has this access as the person whose chat or terminal it serves, whether or
  not that person is signed in. The service opens the connection when a chat,
  terminal, timer, or helper agent of theirs uses the computer, and keeps it
  open. Signing out of Open WebUI does not end this access.

  After a restart or a restore, the service opens the connection again the next
  time the computer is used, if the connection is enabled and the switch is
  still on in the database. After a restore, people sign in again before they
  use a chat or terminal. A timer needs no sign-in when the connection does not
  use Session authentication; when the connection uses it, a timer's call fails.

  The endpoint limit covers requests that reach Open WebUI through the machine
  connection. It does not cover the Tether app's own sign-in. Tether signs in as
  the person and shows Open WebUI in its window, so that sign-in has nearly the
  same access as the person has in a browser. Sign in to Tether with an ordinary
  account, not an administrator's; nothing enforces that. The sign-in lasts up
  to 90 days by default. Signing out in Tether while Open WebUI can be reached,
  or changing the person's password, ends it. Turning Tether off in the admin
  settings disconnects the computer within 15 seconds but does not end the
  sign-in.

  A computer linked with Tether has this machine-connection access the whole
  time it is connected. It ends when the person unlinks the computer in Tether
  and it disconnects. It also ends within 15 seconds after Tether's sign-in ends
  (a restore ends it too), an administrator turns Tether off, or an
  administrator removes an ordinary account's Tether permission.

  Session authentication and cookie forwarding, on a tool server or machine
  connection, give that server a credential that acts as the person using it.
  Whoever runs the server can then act as that person in Open WebUI, beyond the
  tools above, until the credential expires or is revoked. Only an administrator
  can turn either on, and neither is on by default. Use them only for a server
  that you trust with the account of everyone who uses it.

  An instance whose database was first created without the endpoint-restriction
  defaults keeps its stored values, so an administrator must set the limit
  there. To set or change it, open Authentication in the admin settings and turn
  on "API Keys", which shows the fields. Turn on "API Key Endpoint
  Restrictions", enter `/api/v1/mcp` or other paths under "Allowed Endpoints",
  turn "API Keys" off again, and save. The limit applies to requests through the
  machine connection; API keys themselves stay refused whatever that switch
  says.
- The unit keeps `IPAddressDeny=any` and sets
  `IPAddressAllow=localhost 100.64.0.0/10 fd7a:115c:a1e0::/48`: this computer's
  loopback addresses and Tailscale's address ranges. Any computer on the tailnet
  can therefore be a machine or a tool server without a change to the unit, and
  a tool call can send document text to it. The rest of the network and the
  internet stay closed. `100.64.0.0/10` is shared address space (RFC 6598), so
  on a network that also uses it, the limit admits those computers too.
- `ENABLE_LOCAL_WEB_FETCH=false` and `AIOHTTP_CLIENT_ALLOW_REDIRECTS=false` are
  set in the packaged defaults, and Open WebUI reads both from the environment
  at every start. A web link that is added to a chat or a knowledge base, or
  opened by a model, is not fetched from a loopback, private, or tailnet
  address, and redirects are not followed. For a YouTube link, the settings cover
  only the link itself, not the requests of the library that loads the
  transcript. The internet is closed to the service as well, so by default it
  loads no web pages or transcripts.
- Signup, API keys, server-side package installation, profile-image URL
  forwarding, code execution/interpreter, automations, and update checks are
  disabled by the packaged baseline. The household profile also turns off the
  calendar, evaluation arena models, and retrieval query generation.
- Replies to shared chats are turned off, in team folders too; people can still
  read and clone them.

## URL Collection Ownership

Patch `0012-bind-url-collections-to-owner.patch` binds automatically generated
web and YouTube collections to the authenticated user's complete immutable ID.
Names are `url-<32 hex owner digest>-<26 hex URL digest>` (63 characters):
the owner scope has 128 bits and the URL component has 104 bits. Identical URLs
remain stable for one owner and use separate tenants for different owners.
Both generated and supplied names receive the existing write-authorization
check before overwrite, append, or insertion. Owner metadata comes from the
server, overriding metadata supplied by document loaders. Explicit authorized
file and shared-knowledge targets, and administrator access, retain their
existing permissions. The reserved `url-` namespace remains owner-scoped even
when legacy unscoped collections are enabled.

The new tenants use the existing Qdrant hash-based physical collection; no
collection creation or runtime credential expansion is needed. Legacy URL-only
hashes remain untouched because they contain no trustworthy ownership binding.
Reprocess a URL under its actual owner to create the new collection, and
reattach that result where a stored attachment still refers to a legacy hash.
Do not assign legacy data to the first user who requests its URL. An operator
must review any cleanup of legacy points separately.

After the existing candidate acceptance and promotion gates pass, rebuild and
install with `makepkg -si` in this directory and restart with
`sudo systemctl restart open-webui.service`. The prior `0.11.4-4` build/runtime
evidence does not validate this candidate's changed payload. See the
[URL ownership validation record](../../docs/maintainers/open-webui-url-ownership-validation-2026-10-28.md)
for scoped checks and remaining build/runtime gates.

## Household Profile

The packaged `/etc/open-webui/open-webui.env` carries only generic and
security defaults. On their own, they give a fresh instance no model
connection and keep document RAG closed (the retrieval health probe returns
503). The household's provider settings live in a host-owned profile,
`/etc/open-webui/household.env`, which `open-webui.service` reads after the
packaged file, so its values win. The package never ships or overwrites that
file. `/usr/share/open-webui/household.env.example` documents each key, with
placeholders for the host-specific values: `<lemond>` stands for the model
server's origin. The example lives there rather than under
`/usr/share/doc/open-webui/` because the cutover copies it, and pacman
`NoExtract` rules often drop `/usr/share/doc`.

Create the live profile once, before the first start, because the first start
copies the persistent settings into the database. The first command copies the
example only if no profile exists yet, readable by root and the `open-webui`
group:

```sh
sudo test ! -e /etc/open-webui/household.env &&
  sudo install -m 0640 -g open-webui /usr/share/open-webui/household.env.example /etc/open-webui/household.env
sudoedit /etc/open-webui/household.env
```

Replace every `<...>` placeholder. The unit reads the profile with a `-`
prefix, so it starts without one. Its first `ExecStartPre=` step runs as the
`open-webui` user and fails the start, with a journal message, when the
profile exists but is not a file that user can read. systemd retries a refused
start every five seconds, and the first retry that passes is the first start,
so after a refusal run `sudo systemctl stop open-webui.service` before fixing
the profile, and start it again only after both checks below pass. systemd
still silently ignores a profile it cannot parse. Check both before the first
start:

```sh
sudo grep -nE '^[^#]*<[a-z]+>' /etc/open-webui/household.env
sudo systemd-run --quiet --wait --pipe \
  -p EnvironmentFile=/etc/open-webui/open-webui.env \
  -p EnvironmentFile=/etc/open-webui/household.env \
  /usr/bin/env | grep -E '^(ENABLE_OPENAI_API|OPENAI_API_BASE_URLS|RAG_EMBEDDING_MODEL|RAG_RERANKING_MODEL)='
```

The `grep` must print nothing. The `systemd-run` check reads both files the
way the unit does, without the `-`, so a malformed profile fails there; it must
print `ENABLE_OPENAI_API=true` and the profile's URL and model values.

## Mandatory Credentials

The normal service loads these identities automatically on every start. It
fails before importing the application when a required credential is absent or
empty.

| Credential | Authority |
| --- | --- |
| `webui-secret-key` | stable Open WebUI signing key |
| `oauth-client-info-encryption-key` | distinct stable OAuth client-info key |
| `oauth-session-token-encryption-key` | distinct stable OAuth session key |
| `valkey-url` | dedicated Valkey ACL URL |
| `qdrant-runtime-api-key` | collection-scoped runtime `prw` JWT only |
| `session-epoch` | read-only copy of the external root-owned epoch ledger |

Provision the five encrypted service credentials once under the exact paths
declared by `open-webui.service`. The service receives no Qdrant administrative
credential. Manual delivery is not part of ordinary startup; operator handling
is limited to initial provisioning, deliberate rotation, or restore.

## Service Peer Authentication

Since 0.11.4-3, the candidate requires authenticated TLS to both local dependencies.
Loopback address restrictions alone do not authenticate the listener: another
local user can bind a vacant service port during a restart. The wrapper validates
the transport configuration before importing the application, and each new
connection completes certificate and IP-address verification before transmitting
the Qdrant API key or Valkey ACL password, including after reconnects.

| Setting | Required configuration |
| --- | --- |
| `QDRANT_URI` | `https://127.0.0.1:6333` |
| `QDRANT_CA_CERT` | `/etc/qdrant/tls/cert.pem` |
| `VALKEY_CA_CERT` | `/etc/valkey/tls/cert.pem` |
| `valkey-url` credential | `rediss://open-webui:<password>@127.0.0.1:6379/0` |

Provision separate server certificates and private keys using the
[Qdrant cutover](../../docs/maintainers/qdrant-production-cutover.md) and
[household install procedure](../../docs/maintainers/open-webui-household-production-install.md).
Both certificates must have an IP subjectAltName for `127.0.0.1`. The public
certificate files and their parent directories must be root-owned and not
writable by either service; the private keys are readable only by the server
that owns them. A missing or malformed trust file, plaintext endpoint, hostname
other than `127.0.0.1`, credentials, a non-root path, or query in
`QDRANT_URI`, or unsafe Redis URL query prevents startup. This candidate does
not support Qdrant gRPC, Redis cluster or Sentinel modes, or arbitrary
`WEBSOCKET_REDIS_OPTIONS`; leave those disabled or unset.

`0009-authenticate-service-peers.patch` covers both built-in Qdrant vector-store
client constructors with explicit HTTPS, a CA-specific verifying SSL context,
disabled environment proxies, and disabled redirects. The independent
`open_webui_service_tls` module
normalizes the credential-derived Redis URL with `ssl_cert_reqs=required`,
`ssl_check_hostname=true`, and `ssl_ca_certs`, then provides the same URL to the
sync and async Redis clients, Socket.IO, and the starsessions store. `0010-isolate-explicit-redis-trust.patch` keeps the pinned redis-py 8.2.1
sync and async clients trusting only the explicitly configured CA, without
ambient or system authorities, including across reconnects and shared SSL
contexts. Their upstream behavior remains unchanged when no explicit CA is
supplied. The literal loopback IP and required IP SAN remain
part of this package's transport policy; this is certificate-chain verification,
not certificate fingerprint pinning.

For an existing installation, stop Open WebUI, provision the TLS identities and
server configuration, and replace the encrypted `valkey-url` credential with its
`rediss` form. If either service previously accepted plaintext connections,
rotate its API key or ACL password as well. Merge the new TLS defaults from
`/etc/open-webui/open-webui.env.pacnew` if pacman leaves that file, and remove any
plaintext overrides from the household profile. Only after those changes:

```sh
sudo systemctl restart qdrant.service valkey.service
sudo systemctl restart open-webui.service
```

`tests/test_open_webui_service_tls.py` exercises the pinned real clients against
disposable TLS listeners: legitimate authentication succeeds, whereas plaintext,
untrusted, wrong-IP, and replacement listeners receive no synthetic credential.
These tests do not replace a clean Arch build, payload inspection, or the
integrated household acceptance trial. The older 0.11.4-2 artifact and its
candidate-set binding do not validate this TLS candidate.

## zembed Prefixes

zembed expects each input wrapped as a short chat transcript whose system turn
names the input type. The household profile carries the opening part of that
wrapper, with real newlines, as Open WebUI text prefixes:

- `RAG_EMBEDDING_QUERY_PREFIX`:
  `<|im_start|>system\nquery<|im_end|>\n<|im_start|>user\n`
- `RAG_EMBEDDING_CONTENT_PREFIX`:
  `<|im_start|>system\ndocument<|im_end|>\n<|im_start|>user\n`

Each `\n` stands for a real newline. In the profile each value is a
double-quoted string that spans lines, which systemd reads with its newlines
intact. `RAG_EMBEDDING_PREFIX_FIELD_NAME` stays unset, so Open WebUI sends no
`input_type` request field.

Open WebUI 0.14.3 joins a prefix directly to the text. Settings can only
prefix, so the wrapper's closing `<|im_end|>` and newline are not sent. The
zembed semantic canary in
[Acceptance-deploy the Open WebUI household candidate set](https://github.com/nisavid/arch-pkgs/issues/89)
decides whether this is enough. If it fails, the result is escalated for a
decision; neither a formatting adapter nor threshold tuning replaces it.

To set these two prefixes on an instance whose database already holds other
or empty values, use the admin settings. An administrator can see and change
the prefixes under Documents, in the Embedding section, under Advanced
("Query Prefix" and "Content Prefix"). Those two form fields hold a single
line. Text typed or pasted there loses its newlines. The zembed prefixes
contain newlines, so they cannot be entered there, and editing a stored zembed
prefix there removes its newlines. Saving the page without editing the two
fields keeps the newlines intact.

Instead, in the admin settings under Database, "Import Config" takes a JSON
file that sets both prefixes with their newlines. A file with only these two
keys changes only these two settings and takes effect without a restart:

```json
{
  "rag.embedding_query_prefix": "<|im_start|>system\nquery<|im_end|>\n<|im_start|>user\n",
  "rag.embedding_content_prefix": "<|im_start|>system\ndocument<|im_end|>\n<|im_start|>user\n"
}
```

In JSON, each `\n` is a real newline.

## Session Epoch

Initialize epoch zero once before the first service start:

```bash
sudo /usr/lib/open-webui/open-webui-session-epoch-ledger initialize
```

Ordinary starts only read the current value. For a whole-runtime restore, stop
the service and reserve the next epoch before you restore SQLite, Valkey,
Qdrant, or credential state:

```bash
sudo systemctl stop open-webui.service
sudo /usr/lib/open-webui/open-webui-session-epoch-ledger reserve
```

Restore everything, and then start the service. If the service ran before the
restore was complete, stop it after the restore, reserve another epoch, and
start it again. Without these steps, sessions from before the restore can stay
valid.

The restore receipt must bind the reserved epoch. A missing, malformed,
non-forward, or reconstructed-without-complete-evidence ledger is a deployment
failure; do not silently reset it.

The epoch covers sign-in sessions, sign-ins waiting for a second factor, and
second-factor reset tickets. A restore returns everything else in the database
to its state at backup time, including passwords, second-factor settings,
connections, and stored links such as channel webhooks, published calendar
links, and automation webhooks. Afterward, check anything you had changed or
removed since the backup.

Apps are off by default, and this package was not checked with apps on. With
apps on, the service reconnects after a restore to every app that was active
when the backup was made.

After a restore, a coding-agent conversation from before it cannot be resumed.
The next message in that chat starts a new one, and approvals that were still
pending are refused.

A timer that was waiting or running when the backup was made can run after a
restore once it is due, even if it has since run or been canceled.

After a restore, issue a new reset ticket to anyone who was still waiting to
use one.

To reset someone's second factor, run `open-webui mfa reset` as the service's
user, with the service's settings and credentials. Run it while the service is
running, and not between reserving an epoch and starting the service again. The
service accepts a reset ticket only from its own epoch, so a ticket made at
another one must be replaced.

API keys are refused even when the administrator setting that enables them is
on.

## Closed-Route Administrator Commissioning

The packaged service requires an unarchived administrator in the database before
startup completes. An empty database, a database whose administrators are all
archived, a restore without an unarchived administrator, or a failed bootstrap
stops startup before the listener is ready, even when a tailnet route already
exists. Ordinary account creation through password signup, trusted headers,
LDAP, OAuth, SAML, or SCIM also requires an existing unarchived administrator.
Only the credential-driven startup path can create the initial administrator; it
accepts that exception only when the user table has no rows, including archived
users. This invariant does not depend on a separate commissioning marker or on
the persisted signup setting.

The first start happens while no route is published: no tailnet serve
configuration and no Caddy route. Complete [Tailnet Route](#tailnet-route)
steps 1 to 3 before it. A temporary systemd drop-in
supplies `admin-email`, `admin-name`, and
`admin-bootstrap-password` credentials to the launcher. Run
`/usr/lib/open-webui/open-webui-commission-admin` once through a transient
systemd unit that supplies `admin-email`, `admin-name`,
`admin-bootstrap-password`, and `admin-final-password` as protected
credentials—not arguments or environment values—so the complete commissioned
identity is verified.

The helper signs in over the Unix socket and verifies exactly one intended
administrator before it changes anything. It then changes the password through
`/api/v1/auths/update/password`, verifies the bootstrap password is refused,
verifies the final password works, verifies the sole administrator again, and
verifies signup is false. The helper was written for 0.11 and still matches
0.14.3 under the packaged defaults (`ENABLE_BEARER_SESSIONS=true`,
`ENABLE_MFA=false`); its one-second wait after changing the password is a
harmless holdover from 0.11's whole-second revocation. After it succeeds,
consume and remove every bootstrap input and temporary drop-in, restart
`open-webui.service` normally, repeat the postconditions, and only then publish
the tailnet route ([Tailnet Route](#tailnet-route) step 4).

The launcher clears inherited `WEBUI_ADMIN_EMAIL`, `WEBUI_ADMIN_NAME`, and
`WEBUI_ADMIN_PASSWORD`; environment-file overrides cannot replace the protected
credentials. Existing unarchived administrator accounts restart normally
without any bootstrap credentials.

If startup reports that an administrator is required, stop the retry loop with
`sudo systemctl stop open-webui.service`. Keep the route closed while restoring
a commissioned database, or repeat this commissioning procedure with a complete
protected credential set for an intentionally new database. Then run
`sudo systemctl start open-webui.service` and verify the administrator before
publishing the route. Do not enable public signup as a recovery step. SCIM user
provisioning shares the same insertion path and therefore requires an existing
unarchived administrator as well. The existing sole-user role repair in a
configured OAuth or SAML provider stays a separate trusted workflow.

## Tailnet Route

The production route is tailnet-only. `open-webui-tailnet.service` runs a
second `tailscaled`, separate from any system `tailscaled.service`: an
untagged node owned by the owner's tailnet account, in userspace-networking
mode (no TUN, no root), with its own state under `/var/lib/open-webui-tailnet`
and its own LocalAPI socket at `/run/open-webui-tailnet/tailscaled.sock`. It
runs as a dynamic user in the `open-webui-proxy` group, which is how it
reaches the Open WebUI socket. The package installs the unit disabled and
ships no node name. The login, node name, and serve configuration are runtime
state in that state directory, so a later route to another Unix-socket
target under `/run` (not `/run/user`) that the `open-webui-proxy` group can
reach, for example a local TLS terminator, needs no unit change. A target on
`127.0.0.1` or `::1` does not work. The route needs the optional `tailscale`
package.

The unit denies the daemon the host addresses `127.0.0.1` and `::1`, so
tailnet peers reach only what the node itself serves.
[Denying `127.0.0.1` and `::1`](#denying-127001-and-1) explains why and what
it rules out, a DNS caveat, how to clear the stall a port scan can cause, the
tailnet policy the route keeps and a stronger one it does not apply now, the
check to repeat after each `tailscale` upgrade, and the options for a later
custom domain. Do not advertise routes or an exit node from this node; those
would forward traffic to the host's network, which the deny does not cover.

These are production cutover steps. Run them only under the accepted
deployment task, never directly from this package directory (see
[Package Verification](#package-verification)). The commands use the
placeholders `<name>` for the node name and `<tailnet>` for the tailnet's DNS
label; neither belongs in this repository. The LocalAPI socket's directory
admits only root and the daemon's own user, so every `tailscale --socket=...`
command runs under `sudo`.

1. Start the node and log it in once, interactively:

   ```sh
   sudo systemctl enable open-webui-tailnet.service
   sudo systemctl start open-webui-tailnet.service
   sudo tailscale --socket=/run/open-webui-tailnet/tailscaled.sock up --hostname=<name>
   ```

   Then confirm the node's name with
   `sudo tailscale --socket=/run/open-webui-tailnet/tailscaled.sock status --peers=false`.
   If `<name>` was taken, Tailscale adds a suffix; use the name it shows
   as `<name>` from here on.
2. In the Tailscale admin console, disable key expiry for the new node, and
   make sure MagicDNS and HTTPS certificates are enabled for the tailnet;
   `serve --https=443` needs them to obtain the node's certificate. Then
   check the `127.0.0.1` deny from another tailnet computer that has `nc`,
   before any tailnet policy narrows this node to `tcp:443`. Use the Qdrant
   port in `open-webui.env` (6333 by default):

   ```sh
   nc -vz -w 5 <name>.<tailnet>.ts.net 6333
   ```

   It must time out. The daemon logs the failed forward about 130 seconds
   after the probe, so wait at least 140 seconds but no more than five
   minutes; then
   `sudo journalctl -u open-webui-tailnet.service --since=-5min` must show
   the forward to `127.0.0.1:6333` failing (`--since=-5min` ignores lines
   logged more than five minutes before the query, such as those from an
   earlier check). Go on to step 3 only after both; otherwise stop and roll
   back. A connection or a quick refusal means the deny is not in effect.
   One result allows a single retry: a timeout with no forward line usually
   means the tailnet policy blocked the probe (the journal may show a
   `Drop:` line for it instead). Once
   `sudo tailscale --socket=/run/open-webui-tailnet/tailscaled.sock status --peers=false`
   shows the node online, retry once from a device the policy admits.
3. Before the first Open WebUI start, set the canonical origin in the
   [household profile](#household-profile), `/etc/open-webui/household.env`,
   by uncommenting its two origin lines and filling them in:

   ```text
   WEBUI_URL=https://<name>.<tailnet>.ts.net
   CORS_ALLOW_ORIGIN=https://<name>.<tailnet>.ts.net
   ```

   A unit drop-in with `Environment=` lines works too, but set the origin in
   one place only: the profile's values override `Environment=` lines.
   Settle the origin now. `WEBUI_URL` is persistent config: the first start
   copies it into Open WebUI's database, and the stored value wins after
   that, so later edits to this file have no effect. Change it later under
   Admin Panel > Settings > General > WebUI URL. Setting
   `ENABLE_PERSISTENT_CONFIG=false` also lets the environment win, but for
   every persistent setting and only while it stays set.
   `CORS_ALLOW_ORIGIN` is read at every start. A later origin change signs
   every user out and strands their saved passwords, bookmarks, and
   installed web apps, which browsers tie to the old origin.
4. Only after
   [closed-route commissioning](#closed-route-administrator-commissioning)
   succeeds, publish the route:

   ```sh
   sudo tailscale --socket=/run/open-webui-tailnet/tailscaled.sock serve --bg --https=443 unix:/run/open-webui/open-webui.sock
   ```

   Run it exactly as written, as root through `sudo`; do not move it to an
   unprivileged operator account. Since Tailscale 1.98.9
   ([TS-2026-005](https://tailscale.com/security-bulletins#ts-2026-005)),
   `tailscaled` accepts a Unix-socket serve target only from a local admin:
   root, or a user who passes the daemon's `sudo --list tailscale` check
   (the configured operator, if one is set). That check cannot pass inside
   this unit's sandbox, so root is the only admin here.

Verify with
`sudo tailscale --socket=/run/open-webui-tailnet/tailscaled.sock serve status`,
then open `https://<name>.<tailnet>.ts.net/` from another tailnet device and
sign in.

Log uploads are off by default. Upstream `tailscaled` uploads its daemon logs
to Tailscale's log service; the unit sets `TS_NO_LOGS_NO_SUPPORT=true`, so the
sidecar keeps its logs local. Tailscale technical support needs those uploads,
and a tailnet with network flow logs enabled takes a node without them offline
("tailnet requires logging to be enabled"). To opt in, add a drop-in with
`sudo systemctl edit open-webui-tailnet.service`:

```ini
[Service]
UnsetEnvironment=TS_NO_LOGS_NO_SUPPORT
```

then run `sudo systemctl restart open-webui-tailnet.service`. If flow logs
had already taken the node offline, also run
`sudo tailscale --socket=/run/open-webui-tailnet/tailscaled.sock up` to bring
it back. To undo the opt-in, remove the drop-in with
`sudo systemctl revert open-webui-tailnet.service` and restart the service.

Roll back in reverse order. After step 4, `tailscale serve` suggests
`tailscale serve --https=443 off`; run it only in the form below, with `sudo`
and `--socket`, or it reaches the system `tailscaled` instead:

```sh
sudo tailscale --socket=/run/open-webui-tailnet/tailscaled.sock serve --https=443 off
sudo tailscale --socket=/run/open-webui-tailnet/tailscaled.sock logout
sudo systemctl disable open-webui-tailnet.service
sudo systemctl stop open-webui-tailnet.service
```

### Denying `127.0.0.1` and `::1`

In userspace-networking mode, `tailscaled` forwards tailnet TCP and UDP
traffic on any port it does not serve to that port on the host's `127.0.0.1`,
whether the peer used the node's IPv4 or IPv6 tailnet address. That would open
every service that listens on the host's `127.0.0.1`, such as Valkey and
Qdrant, to the tailnet. Tailscale 1.102.2 has no setting that turns the
forward off, and `--shields-up` would also block the serve route. The unit
therefore sets `IPAddressDeny=127.0.0.1 ::1`. The forward never dials `::1`,
so that entry only guards against a future change. Keep the deny unchanged:

- `localhost` (`127.0.0.0/8` and `::1`) and `RestrictNetworkInterfaces=~lo`
  would also block the systemd-resolved stub at `127.0.0.53`, which the
  daemon's system-resolver lookups use on a host that resolves through it.
- `IPAddressAllow=` cannot make a narrow exception. It has no port scope, and
  an allow overrides the deny, so allowing `127.0.0.1` would expose every
  service on `127.0.0.1` again.

The deny does not filter Unix sockets, so the LocalAPI and the Unix-socket
serve target keep working. If these features are enabled on this node later,
the deny breaks each one that uses `127.0.0.1`, `::1`, or `localhost`:

- a serve or Funnel target;
- a `--debug` or metrics listener;
- a SOCKS5 or HTTP proxy listener (`--socks5-server`,
  `--outbound-http-proxy-listen`);
- an `HTTP_PROXY` or `HTTPS_PROXY`;
- a control server given with `up --login-server`.

Taildrive sharing would break whatever its settings, because its file server
always listens on `127.0.0.1`.

On a host whose `/etc/resolv.conf` points at `127.0.0.1` or `::1` (a local
dnsmasq or unbound, for example), the deny also blocks the daemon's
system-resolver lookups. The control client has its own DNS fallback, but no
fallback was found for certificate requests, so the node's HTTPS certificate
may fail to issue on such a host. That is untested.

The deny drops a blocked TCP forward rather than refusing it. The daemon waits
out the host's TCP SYN timeout, about two minutes, holding one of its
forwarding slots, and then logs the failure. One source address can hold at
most two thirds of the slots, so a port scan from one address mostly stalls
that peer itself. Stalling the serve route for every peer takes scans from two
or more addresses, and a peer with both an IPv4 and an IPv6 tailnet address
already has two. If the serve route stops answering after such a scan,
restart `open-webui-tailnet.service`; that clears the slots.

The tailnet keeps its default allow-all policy; the owner chose not to narrow
it for this node. The deny is therefore the control, and the stall above is an
accepted risk that a restart clears. A tailnet policy that admits peers to
this node only on `tcp:443` would be the stronger control, and it remains an
option for later. It drops all other traffic before `tailscaled` forwards it,
so that traffic neither reaches the deny nor holds a slot. If the policy is
ever narrowed, do it only after step 2's check has passed. Tailscale policy
rules only grant access, so a new `tcp:443` rule changes nothing by itself:
the default allow-all rule, and every other rule that covers this node, must
stop covering it. Because a rule cannot exclude one node, narrowing the
allow-all rule changes access across the tailnet; grant other devices the
access they had through it again.

The forwarding code ships in the `tailscale` package, and an upgrade does not
restart this unit. After each `tailscale` upgrade, restart
`open-webui-tailnet.service` so that the new daemon runs (the serve route drops
briefly), then repeat step 2's check. Under a narrowed policy, step 2's `nc`
needs a temporary rule that admits one device to this node on the Qdrant port;
remove the rule after the check. Plain `nc` on the host is no exception: it
can reach the node only through a system `tailscaled` on the host, as another
tailnet device, and the node filters its traffic like any peer's. The
`tailscale` 1.102.2 source suggests that a dial through the node's own socket
(`tailscale --socket=/run/open-webui-tailnet/tailscaled.sock nc`) to the
node's own tailnet address loops back inside the daemon without passing the
policy. That is untested, so do not use it in place of the temporary rule.

If the check fails after an upgrade, do not roll back the route; run
`sudo systemctl disable --now open-webui-tailnet.service` instead, and keep
the sidecar stopped except to repeat the check. Once the check passes, run
`sudo systemctl enable open-webui-tailnet.service`.

A later custom domain is an open choice between two variants. Both use
`serve --tcp=443`, which cannot share port 443 with the current
`serve --https=443` route, so either one replaces that route after it is
turned off:

- TLS passthrough to a local terminator on a Unix socket:
  `serve --bg --tcp=443 unix:/run/<dir>/<sock>`, run as root like any `unix:`
  target. It needs no unit change, but it cannot carry the PROXY protocol, so
  the terminator does not see the client's address.
- A terminator on `127.0.0.2`, an address outside the deny:
  `serve --bg --tcp=443 --proxy-protocol=2 tcp://127.0.0.2:<port>`. The PROXY
  header carries the client's address, but this variant is fragile: it
  breaks if the deny is ever widened, and the terminator must trust PROXY
  headers from `127.0.0.1`, which any local process can forge. It is
  untested.

## Qdrant Filtered Search

`0008-search-without-creating-indexes.patch` stops a filtered `search()` in the
multitenancy Qdrant client (the package uses that mode) from asking Qdrant to
create indexes first. It goes straight to the query, with the tenant condition
and the caller's filter as before. Index creation along with a new collection
stays, and unfiltered searches are unchanged.

- **Why:** Open WebUI added this index step after 0.11.4. The packaged runtime
  token (`prw`, limited to the package's collections) may read and write points
  but not create an index, even one that already exists, so Qdrant answers
  HTTP 403 and the search fails. Without that step, filtered search works as it
  did in 0.11.4, and the token stays as narrow as it is.
- **Unindexed filtering:** these searches (memories in a folder, by
  `metadata.folder_id`; the search for knowledge bases, by
  `metadata.knowledge_base_id`) run without an index on those two fields unless
  one exists. Without one, they need `unindexed_filtering_retrieve: true` in
  Qdrant's strict mode, which is the packaged setting in
  [`../qdrant/qdrant.config.yaml`](../qdrant/qdrant.config.yaml).
- **Scroll paging:** paging is upstream's now. `query()` and `get()` read at
  most `SCROLL_PAGE_SIZE` (1000) points per request, and that page size must
  stay at or below the packaged `max_query_limit`; a test checks both. Lowering
  that limit needs a smaller page size in the same change.
- **Drop condition:** drop 0008 only once a filtered search in an upstream
  Open WebUI release works with a token that may not create indexes, and only
  after checking that against the release.

## Maintenance Baseline

- `authoritative_reference`: same-lane AUR `open-webui` recipe at commit
  `713042bd9585b692ce0ecd02e5e9482d4daee6c2` (0.11.3-1), last compared for
  0.11.4; recipes for later versions have not been checked
- `advisory_references`: upstream `open-webui/open-webui` 0.14.3 PyPI source
  archive and build metadata at tag commit
  `dd63cdd5ee1124ca10ac73bdea8fae7744dc5be5`, source SHA-256
  `2df31dbd115d0b9691114929a920a6848a2eb871fe22ad5311d862df54d44d89`;
  the AUR 0.11.0-1 recipe at `6a65fb1cc4583d1ab9a1215a9cdf74054b36655b`,
  which differs from 0.11.3-1 only in its version strings;
  and repository issues
  [#63](https://github.com/nisavid/arch-pkgs/issues/63),
  [#66](https://github.com/nisavid/arch-pkgs/issues/66), and
  [#67](https://github.com/nisavid/arch-pkgs/issues/67)
- `divergence_notes`:
  - Support Arch Python 3.14 while leaving the exact upstream Pydantic and
    Psycopg requirements unchanged.
  - Externalize the accepted system ML/native providers and package the
    non-system application closure privately with exact hashes.
  - Leave out `datasets`, and with it the local `transformers` text-to-speech
    engine ([Packaged Boundary](#packaged-boundary)).
  - Leave out `chromadb` and what only it needs, and keep a system `orjson` out
    of the service ([Packaged Boundary](#packaged-boundary)).
  - Leave out the private distributions' command-line programs, including
    `monty` ([Packaged Boundary](#packaged-boundary)).
  - Select fixed releases of ten private distributions instead of the
    versions in upstream's `uv.lock`, each for a published advisory
    ([Private Python closure](#private-python-closure)).
  - Select newer releases of five frontend packages instead of the versions in
    upstream's `package-lock.json`, each for a published advisory
    ([Frontend package versions](#frontend-package-versions)).
  - Freeze the frontend build, Unix-socket-only service, external-reranker
    failure boundary, automatic credential delivery, and forward-only session
    epoch as package-owned source and service assets.
  - Ship a disabled, unprivileged userspace `tailscaled` unit for the
    tailnet route, with the host's `127.0.0.1` and `::1` denied to it and log
    uploads off unless the operator opts in; its login and serve
    configuration stay runtime state.
  - Run filtered multitenancy searches without asking Qdrant to create indexes
    first, so they work with the packaged runtime `prw` token
    ([Qdrant Filtered Search](#qdrant-filtered-search)).
  - Authenticate the local Qdrant and Valkey peers with verified TLS before
    sending service credentials ([Service Peer Authentication](#service-peer-authentication)).
  - Keep the model provider and household choices out of the packaged
    defaults: the unit reads an optional host-owned profile after them, and
    the package ships only its documented example
    ([Household Profile](#household-profile)).
- `update_notes`:
  - Recompute the complete private closure from the immutable release lock and
    selected optional runtime backends; a digest without the full lock is not a
    package input.
  - Regenerate `.SRCINFO`, verify every immutable source, apply every patch with
    zero ambiguity, build in a clean environment, inspect the entire payload,
    and pass the provider-boundary verifier.
  - Keep the package deferred and excluded from publication until the complete
    G0-G4 Open WebUI contract passes against the exact package/provider tuple.

## Package Verification

### Source review and candidate acceptance

The [source-verification workflow](../../.github/workflows/open-webui-package.yml)
runs Arch's `makepkg --verifysource` as an unprivileged user and compares
`makepkg --printsrcinfo` with the committed metadata. It retains the source
commit, package tree, toolchain inventory, recipe digests, and verification
logs. Together with the repository consistency gate and code review, these
checks validate a source correction; they do not build or accept a package.

The TLS candidate remains deferred and publication-ineligible. Before calling
the package update complete, the candidate-build work under
[#88](https://github.com/nisavid/arch-pkgs/issues/88) must build the reviewed
package tree, inspect the actual payload, pass the provider-boundary verifier
against genuine system-provider metadata, and bind the resulting archive.
The exact candidate then needs the integrated TLS-enabled restore/rollback
trial under [#89](https://github.com/nisavid/arch-pkgs/issues/89) and promotion
under [#90](https://github.com/nisavid/arch-pkgs/issues/90). Merging a deferred
source correction does not advance those package or deployment gates.

### Private Python closure

`open-webui-private-requirements.lock` is generated from the exact 0.14.3
source archive, whose upstream `uv.lock` is SHA-256
`e4856018f0286c06f32d1b79ea15708f86fad3746d22c0ea24df552bc432883a`.
The package-local constraints select the 161 audited release versions,
including the `qdrant-client==1.20.0` optional backend and its
`portalocker==3.2.0` dependency. The separate provider list removes the 20
pacman-owned distributions, and the verifier's `EXPECTED_OMITTED` removes
`datasets`, which nothing provides. `EXPECTED_REMOVED` removes `chromadb` and
the 20 distributions that upstream locks only for it. `typer`, `shellingham`,
and `packaging` also come in only through `chromadb`, but the code that stays
imports them, so `EXPECTED_RETAINED` keeps them. The verifier fails when a
removed distribution is in the lock, or when upstream's lock no longer gives
exactly these two sets. Resolution is fixed to CPython 3.14 on
`x86_64-unknown-linux-gnu`, uv 0.12.5, and the recorded index cutoff,
`2026-12-18T17:27:25Z`: the first whole second after PyPI recorded the 0.14.3
source archive upload. The lock therefore admits only index files that
existed when upstream published the release.

Ten versions deliberately diverge from upstream's `uv.lock`, each for a
published advisory:

| Package | Upstream | Selected | Advisories, with the version that fixes each |
| --- | --- | --- | --- |
| `anyio` | 4.14.0 | 4.14.2 | GHSA-3w57-8xmc-8v26, GHSA-5p39-cfhj-2xmp, and GHSA-82r6-8w77-94w6 (4.14.2) |
| `certifi` | 2026.6.17 | 2026.11.20 | GHSA-6q48-6c7w-9gw2 (2026.10.18) |
| `h2` | 4.3.0 | 4.4.1 | GHSA-6hr6-w5qg-qmwg (4.4.1) |
| `hpack` | 4.1.0 | 4.2.0 | GHSA-8v8h-hg4w-mvq2 (4.2.0) |
| `mako` | 1.3.12 | 1.4.3 | GHSA-5639-2j2p-m4mx (1.4.2) |
| `multidict` | 6.7.1 | 6.9.1 | GHSA-54p9-h82j-f925 (6.9.1) |
| `opentelemetry-api` | 1.44.0 | 1.45.3 | GHSA-xcq7-p3pf-p88h (1.45.1) and GHSA-mf5v-w3w3-f6cg (1.45.2) |
| `pyasn1` | 0.6.3 | 0.6.5 | GHSA-m4p7-r5rc-7g4j, GHSA-8ppf-4f7h-5ppj, and GHSA-hm4w-wwcw-mr6r (0.6.4); GHSA-2qm8-x737-gmw5, GHSA-9m75-vc3g-4x39, GHSA-fm9c-5rcf-2q5p, and GHSA-mm57-4v3p-rchx (0.6.5) |
| `pypdf` | 6.21.4 | 7.2.0 | GHSA-vxwm-8m4v-3m2w (7.2.0) |
| `urllib3` | 2.7.0 | 2.8.1 | GHSA-8988-9cw3-xx77, GHSA-gh4c-6fx4-qh6g, and GHSA-vxq7-64xx-v4gw (2.8.0) |

PyPI published every selected version before the index cutoff. The lock
verifier records each pair in `EXPECTED_SECURITY_OVERRIDES` and accepts it
only while upstream still locks the version in the second column, so a release
refresh must revisit it. The AnyIO decision is
[#118](https://github.com/nisavid/arch-pkgs/issues/118). The overrides cover
the server closure only. The release wheel's browser-side Pyodide files keep
upstream's own copies of `anyio`, `certifi`, and `urllib3`.

`tests/test_open_webui_pdf_loader.py` runs upstream's PDF loader on small PDFs
and records where pypdf 7.2.0 returns different text from 6.21.4. CI runs it
with the pinned pypdf and fails if a test skips. To test a built package, set
`OPEN_WEBUI_PRIVATE_SITE` to its private site-packages directory.

Regenerate and verify the lock from an exact downloaded source archive with:

```bash
./generate-open-webui-private-lock.zsh ./open_webui-0.14.3.tar.gz
```

The generator verifies the source and upstream-lock digests, emits hashes for
every selected distribution, and runs the package-local structural verifier
before replacing the lock. Update the constraint/provider manifests and the
bound constants deliberately when changing the release or provider boundary.

### Frontend package versions

Five frontend packages deliberately diverge from upstream's `package-lock.json`,
each for a published advisory. `0013-select-frontend-releases.patch` changes only
the npm manifest and lock:

| Package | Upstream | Selected | Advisories, with the version that fixes each |
| --- | --- | --- | --- |
| `dompurify` | 3.4.17 | 3.5.0 | GHSA-qm7q-q8h9-jg8q (3.4.18) and GHSA-hrxw-jjj6-2g2j (3.5.0) |
| `es-toolkit` | 1.47.0 | 1.53.1 | GHSA-mc5p-3gj7-h877 (1.53.1) |
| `katex` | 0.16.47 | 0.18.2 | GHSA-238p-pmpm-9mq7 (0.18.2) |
| `mammoth` | 1.12.0 | 1.12.3 | GHSA-fp33-4hh4-xjj5 (1.12.3) |
| `xlsx` | 0.18.5 | 0.20.3 | GHSA-4r6h-8v6p-xvw6 (0.19.3) and GHSA-5pgg-2g8v-p4x9 (0.20.2) |

`katex` 0.18.2 is outside the range that `mermaid` declares, so an npm override
gives `mermaid` the same copy. SheetJS publishes `xlsx` after 0.18.5 only on its
own site, not on the npm registry. OSV lists no fixed version for the two `xlsx`
advisories, so a scanner may still name 0.20.3; the versions in the table are
SheetJS's. `xlsx` 0.20.3 has no dependencies, so `adler-32`, `cfb`, `codepage`,
`frac`, `ssf`, `wmf`, and `word`, which only 0.18.5 needed, leave the lock.

A release refresh must revisit the patch. It stops applying when upstream changes
one of these lock records.

### Offline dependency closures

The recipe binds two versioned release assets as `noextract` sources:

- `open-webui-npm-offline-closure-0.14.3.tar.zst` contains the 1,268 unique
  tarballs required by the release lock with `0013` applied. All come from the npm
  registry except `xlsx`: `npm-offline-closure.py` accepts that one tarball by its
  exact URL and SHA-512 integrity, and refuses every other source. The tracked
  manifest binds all 1,312 lock records to their integrity values and archive
  members. `prepare()` verifies the archive and seeds an isolated npm cache;
  the frontend build then runs `npm ci --offline`.
- `open-webui-python-offline-closure-0.14.3-cp314-x86_64.tar.zst` contains the
  161 wheels selected for CPython 3.14 on x86_64 Linux. Its embedded manifest
  binds every file to the private requirements lock. `prepare()` verifies safe
  members and exact identities before extraction; installation uses
  `uv --offline --no-index --require-hashes` against only that wheelhouse.

The data of the default tokenizer, `cl100k_base.tiktoken`, is an ordinary
checksummed source and is in neither archive. The package installs it read-only
under `/usr/share/open-webui`, and `open-webui.tmpfiles` links it into the
tokenizer cache. To check it in a built package, unpack the package and run this
from the repository root; with the variable set, nothing is skipped:

```bash
OPEN_WEBUI_PRIVATE_SITE=<unpacked package>/opt/open-webui/lib/python3.14/site-packages \
  python3 -m unittest tests.test_open_webui_tokenizer_data
```

The closure helpers are deterministic and reject extra, missing, unsafe, or
digest-mismatched members. Regenerate candidate archives in disposable output
directories, compare two independent outputs byte-for-byte, and publish only
the reviewed bytes at the recipe's versioned build-input release:

```bash
patch --fuzz=0 -d open_webui-0.14.3 -Np1 -i "$PWD/0013-select-frontend-releases.patch"
python npm-offline-closure.py materialize \
  --lock open_webui-0.14.3/package-lock.json \
  --manifest npm-offline-closure-manifest.json \
  --archive open-webui-npm-offline-closure-0.14.3.tar.zst \
  --cache npm-download-cache

python python-offline-closure.py materialize \
  --lock open-webui-private-requirements.lock \
  --output python-closure
python python-offline-closure.py archive \
  --lock open-webui-private-requirements.lock \
  --manifest python-closure/manifest.json \
  --wheelhouse python-closure/wheelhouse \
  --output open-webui-python-offline-closure-0.14.3-cp314-x86_64.tar.zst
```

The 0.14.3 archives were generated this way twice, in independent output
directories with separate download caches, and both runs matched byte for
byte. The recipe fetches the npm archive from its
`open-webui-0.14.3-offline-closures-v2` build-input release; `-v1` holds the
archive for upstream's unchanged lock. The Python archive has a release of its
own, named after its lock: `open-webui-0.14.3-python-closure-` plus the first 8
hex characters of `open-webui-private-requirements.lock`'s sha256. A new lock gets a new
release, and an unchanged closure is never republished. If the closure's
bytes ever change for the same lock, for example after a tooling or format
change, publish them under a new release with a `-2` suffix rather than
replacing an asset.

For 0.11.0, these inputs removed the dependency-network blocker. The
subsequent no-egress 0.11.0 pkgrel-3 build and payload-inspection gate passed
and is recorded in
[`docs/maintainers/open-webui-offline-package-build-2026-08-19.md`](../../docs/maintainers/open-webui-offline-package-build-2026-08-19.md).
Reproduce that v1 whole-archive inspection receipt from the exact retained
`0.11.0-3` package with the archived verifier. From this package directory, verify
the verifier and its original provider manifest before read-only inspection:

```bash
(
  set -eu
  historical_inspector=../../docs/maintainers/evidence/source-snapshots/5f21b1cb3870867401721acddeef7e919adfe656/packages/open-webui/inspect-open-webui-package.py.txt
  printf '%s  %s\n' \
    a49f63893fd0dd7d07b3215b7175cf86ee3cf815fde016f7fa6e67554e235cc5 \
    "$historical_inspector" \
    fdf91cf245d0f5050229b5ea8ef4067c997f79f012e06a16b18e740981b395a3 \
    "${historical_inspector%/*}/open-webui-system-providers.txt" | sha256sum --check -
  python "$historical_inspector" \
    open-webui-0.11.0-3-x86_64.pkg.tar.zst \
    -o open-webui-0.11.0-3-package-inspection.json
  cmp open-webui-0.11.0-3-package-inspection.json \
    ../../docs/maintainers/evidence/open-webui-offline-package-inspection-2026-08-19.json
)
```

The receipt binds every archive member by path, type, mode, ownership, size,
content digest, and link target while keeping the full 28,087-member listing
out of the repository. The inspector rejects unsafe paths, ownership or modes,
links, duplicate members, installer metadata, externalized server providers,
removed distributions, private command-line programs, and package-build
residue.
Python is used for this helper because the contract depends on structured tar
metadata and canonical JSON; it never extracts or executes package payloads.

The published v1 receipt binds the archived inspector's exact SHA-256. Keep
those verifier bytes immutable at their versioned snapshot path. The maintained
`inspect-open-webui-package.py` now emits
`arch-pkgs.open-webui.package-inspection.v3`. Version 2 added the requirement
for `open_webui_service_tls.py` in the private Python site-packages directory.
Version 3 also requires `sitecustomize.py` there and the tokenizer data at
`/usr/share/open-webui/cl100k_base.tiktoken`, rejects the removed
distributions, and lists them in `payload.removed_distributions_absent`. It
also checks the two helpers' first lines, and rejects any other executable
Python file, any executable file in the private site-packages directory whose
name does not match `*.so` or `*.so.*`, a `bin` directory there, and anything
at the path the launcher gives as `MONTY_BIN`. Use that maintained v3 inspector
for the current candidate. The v2 inspector that the 0.11.4-4 validation record
binds is kept at its own snapshot path. A changed receipt contract requires a
new schema; retain any previously bound helper at an immutable versioned path
instead of rewriting its historical checkpoint.

That checkpoint does not make the package accepted: the
integrated provider, restore, and rollback evidence of the one integrated trial
set must still pass under
[Acceptance-deploy the Open WebUI household candidate set](https://github.com/nisavid/arch-pkgs/issues/89).

```bash
makepkg --verifysource
makepkg -f
```

Do not enable or start the candidate on a production route from this package
directory. Staging, disposable install, commissioning, evidence capture,
promotion, cutover, rollback, and soak belong to their accepted implementation
and deployment tasks and must bind exact package/archive identities.
