<h1>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset=".github/assets/misko-logo-dark.svg" />
    <img src=".github/assets/misko-logo-light.svg" alt="Mişko" height="96" />
  </picture>
</h1>

[English](README.md) · Kurmancî

Pergala birêvebirina testên tevgerî ji bo mişkên laboratuwarê.

Mişko ji cihekî tenê ezmûnên tevgerî yên ku li laboratuwarên biyolojiyê li ser
mişkan têne kirin bi rê ve dibe: mijar û giraniyên wan, ezmûn û komên di nav wan
de, destwerdan, protokol û jîngeh, testên bi xwe, vîdyoyên ku ji bo her testê
têne tomarkirin, û pîvanên ku workerek dîtina kompîturê ji wan vîdyoyan derdixe.

[![Mişko li ser weşanê ye! 🐭](.github/assets/video.jpg)](https://youtu.be/CGzqYK24f88)

> **Ev branch ji nû ve avakirinek e.** Backend bi Go ye, û
> [backend/README.md](backend/README.md) her endpointeke amadekirî bi hûrgilî
> belge dike. Berî ku
> [epica ji nû ve avakirinê](https://github.com/HappyHackingSpace/Misko/issues/123)
> biqede, divê tu release an bicîhkirin neyê kirin: hilanîna vîdyoyan hîn li
> hember bucketeke rastîn nehatiye ceribandin, û workerê analîzê tenê li ser
> vîdyoyên sentetîk hatiye testkirin.

## Stacka teknolojiyê

| Qat      | Teknolojî                                         |
|----------|---------------------------------------------------|
| Backend  | Go 1.27 · pgx · sqlc · PostgreSQL 18               |
| Frontend | Vue 3 · Vite · Vue Router · Pinia · vue-i18n       |
| Worker   | Python · PyAV · NumPy · SciPy                      |
| Hilanîn  | Google Cloud Storage (bucketa taybet, URLyên îmzekirî) |
| Binesazî | Docker · Docker Compose · Nginx · GitHub Actions   |

## Rêxistina depoyê

```
Misko/
├── docker-compose.yml       # local stack: db + migrate + setup + backend + jobs + frontend
├── docker-compose.prod.yml  # pull-based deployment from prebuilt images
├── .env.example             # variables docker-compose.yml reads
│
├── backend/                 # Go API (modular monolith, clean architecture)
│   ├── cmd/api              # the HTTP server
│   ├── cmd/bootstrap        # migrate the schema, create the laboratory, register workers
│   ├── cmd/jobs             # queues analysis runs, requeues expired leases
│   ├── internal/<domain>/   # domain / application / adapters per domain
│   ├── schema/              # numbered SQL migrations, applied in order and recorded
│   └── tests/               # architecture policy and end to end harness
│
├── frontend/                # Vue 3 panel (Nginx serves it, proxies /api)
├── worker/                  # Morris water maze analysis worker (Python)
└── docs-site/               # documentation published to GitHub Pages
```

## Destpêka bilez (Docker)

Tevahiya stackê bi sê fermanan. Schema û rêveberê yekem bi eşkereyî têne
sazkirin, qet di destpêkirina containerê de na. Piştî kişandina guhertoyeke nû,
berî `up` dîsa `migrate` bixebitîne: ew tenê migrationên li bendê bi kar tîne.

```bash
cp .env.example .env                                        # optional: every value has a default
docker compose --profile setup run --rm migrate             # install or upgrade the schema
docker compose --profile setup run --rm setup               # create the laboratory and the administrator
docker compose up -d                                        # start the API, the jobs process and the panel
```

Gava `setup` şîfreya rêveberê ya hatiye çêkirin **tenê carekê** li termînala te
çap dike. Ew qet di logê de nayê nivîsandin. Berî girtina termînalê wê kopî bike;
heke dixwazî wekî pelekê bistînî, `-credentials-file /out/admin.txt` lê zêde bike
û peldankekê li `/out` mount bike.

- Panel: http://localhost:8080
- API: http://localhost:4000/api (tenduristî li `/api/health`, amadebûn li `/api/ready`)

Bi `ADMIN_EMAIL` (pêşdanasîn `admin@misko.local`) û wê şîfreyê têkeve, paşê wê
biguherîne û bikarhênerên din ji ekrana **Users** biafirîne.

Vîdyo û derketinên analîzê li ser volumeya Dockerê ya `local-videos` têne
hilanîn: backend bi `LOCAL_STORAGE_DIR=/data/videos` dixebite û URLyên îmzekirî
yên barkirin û xwendinê bi xwe di bin `/api/local-storage/` de pêşkêş dike, ji
ber vê yekê stack hesabeke Google Cloudê naxwaze. Ji bo ku li şûna wê bucketeke
taybet a Cloud Storageê bi kar bînî, `GCS_BUCKET` (û `GCS_SIGNER_EMAIL`) diyar
bike; bucket pêşanî digire.

Database êdi li ser volumeya `postgres-data` dijî. Volumeyên kevntir ên
`foundation-db` û `db-data` êdi nayên mountkirin û destê xwe lê nayê dayîn, ji
ber vê yekê destpêkirina yekem piştî vê guhertinê bi databaseke vala dest pê
dike: `migrate` û `setup` dîsa bixebitîne, û gava êdi hewcedariya te bi volumeyên
kevn nemîne, wan bi `docker volume rm` jê bibe.

## Pêşxistina herêmî

PostgreSQL di Dockerê de û sepanan ji çavkaniyê bixebitîne.

```bash
docker compose up -d db
```

**Backend** (termînalek). Pêvajoyên Go pelên `.env` naxwînin, ji ber vê yekê
guherbaran export bike; `backend/.env.example` wan rêz dike.

```bash
cd backend
export DATABASE_URL='postgres://misko:misko_local_only@127.0.0.1:5432/misko_foundation?sslmode=disable'
export JWT_SECRET="$(openssl rand -base64 48)"
go run ./cmd/bootstrap migrate
go run ./cmd/bootstrap setup
export LOCAL_STORAGE_DIR="$PWD/.local-storage"   # optional: videos without GCS
go run ./cmd/api                      # http://localhost:4000
```

Workerek ku ji çavkaniyê bi `MISKO_API_URL=http://localhost:4000` hatiye
destpêkirin, bi heman URLya bingehîn digihîje hilanîna herêmî. Tokena wê ji
`go run ./cmd/bootstrap register-worker` bistîne (carekê tê çapkirin), an berî
`setup` `WORKER_BOOTSTRAP_TOKEN` export bike da ku `dev-worker`ek bi wê tokena
naskirî were çandin (dema `APP_ENV=production` be, tê redkirin).

**Frontend** (termînala duyem):

```bash
cd frontend
npm install
npm run dev                           # http://localhost:5173, /api proxied to :4000
```

## Ferman

### Backend (`make` di `backend/` de)

| Ferman | Danasîn |
|---------|-------------|
| `make check` | gofmt, `go vet` (bi û bê tagê integrationê), `sqlc diff`, test bi race detectorê, `govulncheck` |
| `make test` | Testên yekîneyê bi race detectorê |
| `make integration` | Testên entegrasyonê li hember PostgreSQLeke rastîn |
| `make generate` | Koda queryyên sqlc ji nû ve çêke |
| `make build` | Binaryên `api`, `bootstrap` û `jobs` ava bike |

### Frontend (`npm` di `frontend/` de)

| Ferman | Danasîn |
|---------|-------------|
| `npm run dev` | Servera pêşxistinê ya Vite |
| `npm run build` | Avakirina ji bo production |
| `npm run lint` | ESLint |
| `npx playwright test` | Testên gerokê li hember servera APIyê ya end to end |

### Worker (`worker/`)

| Ferman | Danasîn |
|---------|-------------|
| `pytest` | Testên workerê, fixtureya pîvanê ya navzimanî jî tê de |

## API

Her endpoint, destûr û qaydeyên wê di
[backend/README.md](backend/README.md) de belgekirî ne. Bi kurtî: li
`POST /api/auth/login` têkeve, paşê `Authorization: Bearer <token>` bişîne, û
workerên analîzê li ser rêyên xwe `Authorization: Worker <token>` bi kar tînin.
Endpointên lîsteyê `{ "data": [...], "total": n, "page": n, "pageSize": n }`
vedigerînin.

## Belge

Belgeyên weşandî di `docs-site/` de ne û bi Îngilîzî û Tirkî li
[GitHub Pages](https://happyhackingspace.github.io/Misko/) têne bicîhkirin.
Bicîhkirina ji wêneyên berê avakirî di [docs/DEPLOY.md](docs/DEPLOY.md) de tê
ravekirin.

## CI

Pipelineyên GitHub Actions ên li gorî rêyan parzûnkirî:

- **Backend CI** bi servîseke PostgreSQLê: `make check`, `make integration`,
  `make build`, û avakirina containerê.
- **Frontend CI**: lint, build, testên gerokê li hember servera APIyê ya end to
  end, û avakirina containerê.
- **Worker CI**: testên workerê Python.
- **Workflows CI**: her pelê workflowê bi actionlint tê lintkirin, ji ber vê yekê
  workfloweke şikestî li şûna bicîhkirinê di kontrolekê de têk diçe.
- **Docs**: dema di bin `docs-site/` de guhertin hebin, malpera belgeyan tê
  weşandin.

## Rêxer

Çi qediyaye û çi paşê tê, li
[rûpela rêxerê](https://happyhackingspace.github.io/Misko/roadmap/) e; karên
vekirî di [issueyên GitHubê](https://github.com/HappyHackingSpace/Misko/issues)
de têne şopandin.

## Dîroka stêrkan

[![Nexşeya dîroka stêrkan](https://api.star-history.com/svg?repos=HappyHackingSpace/Misko&type=Date)](https://star-history.com/#HappyHackingSpace/Misko&Date)

## Lîsans

[MIT](LICENSE) © Happy Hacking Space
