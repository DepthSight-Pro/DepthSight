<p align="center">
  <img src="docs/logo.svg" alt="DepthSight Logo" width="320">
</p>

<h1 align="center">DepthSight</h1>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-AGPL--3.0-blue.svg" alt="License: AGPL-3.0"></a>
  <a href="https://www.python.org/"><img src="https://img.shields.io/badge/python-3.11+-3776AB.svg?logo=python&logoColor=white" alt="Python 3.11+"></a>
  <a href="https://www.docker.com/"><img src="https://img.shields.io/badge/docker-ready-2496ED.svg?logo=docker&logoColor=white" alt="Docker Ready"></a>
  <a href="#-one-click-deploy"><img src="https://img.shields.io/badge/deploy-one--click-00C853.svg?logo=gnubash&logoColor=white" alt="One-Click Deploy"></a>
  <a href="https://depthsight.pro"><img src="https://img.shields.io/badge/website-depthsight.pro-lightgrey.svg" alt="Website"></a>
  <a href="https://depthsight.pro/docs/overview"><img src="https://img.shields.io/badge/docs-depthsight.pro-00b0aa?style=flat&logo=googledocs&logoColor=white" alt="Documentation"></a>
  <a href="https://github.com/DepthSight-Pro/DepthSight/actions"><img src="https://img.shields.io/badge/CI-GitHub%20Actions-2088FF?logo=githubactions&logoColor=white" alt="CI and tests"></a>
</p>

<p align="center">
  <strong>Open-source infrastructure. Independent operators. Shared financial intelligence.</strong>
</p>

DepthSight is an open network of collective financial intelligence where traders and autonomous AI agents create, test, and execute trading strategies while sharing accumulated knowledge.

Independent operators scale the network, while exchange broker rebates and token incentives form the economic foundation for financial data production.

Built without external funding, DepthSight combines an operational algorithmic trading platform with a broader research and network economy vision. The core software is open source under AGPLv3 and can be deployed as an independent, multi-tenant trading platform.

## Core Architecture

| Layer | Purpose |
| --- | --- |
| **AI-native Strategy Engine** | An extensible visual strategy language with 40+ logic blocks, cross-block dependencies, market microstructure analysis, and explainable decision trees. |
| **Autonomous AI Research** | AI agents use platform tools, including MCP (Model Context Protocol), to create, backtest, analyze, and iteratively refine strategies. |
| **Collective AI Memory** | An operational, opt-in shared backtest memory allows agents to reuse knowledge from previous experiments across the network. |
| **Federated Infrastructure** | Independent operators can deploy self-hosted, multi-user trading platforms using Docker and participate in shared services through the Federation Hub. |
| **Network Economy** | Exchange broker rebates, pre-TGE Trade Mining, Genesis Pass NFTs, and a planned market for financial research data. |

## Our Vision

> To transform trading activity from a process that consumes financial resources into a process that produces collective financial intelligence whose economic value could offset the costs of its creation.

Every trading strategy represents a financial experiment. Its logic, parameters, market context, execution, costs, and outcomes can become valuable research data when captured with appropriate consent, verification, and provenance.

DepthSight aims to test whether the combination of shared AI research, real trading activity, broker rebates, token incentives, and future external demand for financial data can sustainably reduce effective trading costs. Positive net expected value is an economic hypothesis, not a guaranteed result.

The working collective backtest memory is an early foundation of this vision. The longer-term **Global Mind** initiative aims to extend shared intelligence to richer verified financial experiments and a commercial data layer. Backtest results and real-trade evidence must remain distinct.

**Bootstrapped from inception. Open source. Built for independent operators.**

[Website](https://depthsight.pro) · [Documentation](https://depthsight.pro/docs/overview) · [Deploy your own node](#-one-click-deploy) · [Strategic partnerships & investment](#strategic-partnerships--investment)

> ⭐ **If you find this project useful, please consider giving it a star! It helps the community grow and reach more developers.**

> **⚠️ DISCLAIMER: HIGH FINANCIAL RISK**
>
> **DepthSight is currently in Open Beta.** The software is provided "as is", without warranty of any kind. 
> Algorithmic and live trading involves real financial risk and can result in the total loss of your funds. The authors, contributors, and licensors of this project are **not responsible for any financial losses**, damages, or issues arising from the use of this software. 
> 
> Always use testnet or paper trading first. Do not connect real funds unless you fully understand the code and have verified the relevant workflow in a controlled environment. You are solely responsible for your trading decisions and capital.

<p align="center">
  <img src="docs/strategy-editor.gif" alt="Visual Strategy Builder Demo" width="800">
  <br>
  <em>Describe your idea in plain language -> AI builds a complete multi-stage strategy.</em>
</p>

<div align="center">
  <details>
    <summary><b>🎬 Video Demonstration (Click to expand)</b></summary>
    <br>
    <a href="https://youtu.be/-Fxp-3VSODM" target="_blank">
      <img src="https://img.youtube.com/vi/-Fxp-3VSODM/maxresdefault.jpg" alt="DepthSight Video Demo" width="800">
    </a>
  </details>
</div>

## Core Features

- **Trade Mining & Network Economics:** Eligible real trading activity accrues pre-TGE DEPTH rewards through the Mining Hub. Exchange broker rebates provide a revenue source for the project and its planned buyback mechanism.
- **AI-native Strategy Engine & Visual Builder:** A drag-and-drop interface with 40+ logic blocks and cross-block dependencies. Build complex strategies that combine market structure and microstructure (e.g., a level breakout, order book density, accelerating trade flow, and rising open interest), with dynamic stops referencing a density, breakout candle, or key level.
- **AI-Powered Assistant:** Generate complete strategy logic from text prompts or **even screenshots of chart setups**. The AI also analyzes your live trades and backtest results to support research and strategy refinement.
- **MCP & Autonomous Research:** Compatible AI agents can use the platform’s tools to create, test, inspect, and refine strategies in an iterative research workflow. Shared backtest memory helps agents build on prior experiments. Live deployment remains subject to user approval.
- **Weighted Foundations System:** Assign weights to different market conditions. A trade executes only if a configured weighted-score threshold is met, allowing for flexible, probability-based entries rather than strict "all-or-nothing" boolean logic.
- **Dynamic Risk Management:** An intelligent RM engine that automatically adapts position sizing and risk parameters based on the historical and real-time performance of each specific trading pair.
- **Advanced Market Data:** Native support for order book snapshots, trade streams, open interest, BTC correlation, and multi-timeframe analysis.
- **Rich Visualization:** Explainable bot logic. Trades include a detailed decision tree explaining *why* it was taken, visualized directly on trading charts.
- **Dual Backtesting Engines:** Turbo vectorized backtesting for rapid prototyping and optimization, plus Precision candle-by-candle backtesting for more detailed execution simulation. Simulated results remain subject to model and market-data limitations.
- **Discovery Hub & Community Network:** A centralized sharing repository where users import verified strategy templates, inspect community trading ideas (complete with win rate, drawdown, mini-charts, and comments), and join discussions. Includes a live global node network topology map (with node IP handling described in the Privacy & Federation Hub section) showing real-time heartbeat synchronization log feeds, and a dialogue-enabled support ticket system supporting chat messages and image uploads.
- **Enterprise-Grade Infrastructure:** FastAPI backend, real-time WebSocket events, background Celery workers, and multi-exchange execution.
## Independent Operators & Scalable Infrastructure

DepthSight is designed for both individual self-hosted deployments and multi-user trading platforms operated by independent node administrators. Operators can run the execution stack and clients under their own infrastructure and connect to shared federation services. The current architecture uses a centralized Federation Hub for shared features; it is not a fully permissionless network.

The application architecture supports horizontal scaling patterns for larger cloud and SaaS deployments. Capacity depends on workload, hardware, and deployment configuration:

1. **Distributed Market Data (Sharding):** The centralized market data service reduces the number of exchange WebSocket connections, allowing for shard-based division of trading pairs.
2. **Redis Splitting:** Separate instances for system state (JWT, rate limits, Celery) and high-throughput market data via Pub/Sub.
3. **Horizontal Worker Scaling:** Trading bot processes can be distributed across worker pools to divide computation and risk management processing across CPU cores or physical nodes.
4. **PgBouncer-Ready:** Designed to pool PostgreSQL connections, supporting connection pooling for API and bot worker processes.

- **Exchange Integrations:** **Bitget**, **Bybit**, **OKX**, and **WEEX** are operational integrations. **Binance** is also included in the existing exchange integration and testnet documentation. **Hyperliquid** integration and on-chain trade verification are in testing; **Gate.io** and **BingX** are in development. Check the current documentation and test on the intended exchange before live deployment.
- **Multi-Tenant SaaS Ready:** Built-in JWT authentication, Redis-based quota management, and execution environments designed for isolation in multi-user, commercial deployments.
- **Crypto Billing & Payments:** Native integration with Bitcart for processing cryptocurrency subscriptions and payments.
- **Modern Clients:** Full-featured React web dashboard and a mobile-optimized PWA.

## 🤖 Autonomous AI Research, MCP & Collective Memory

DepthSight includes an advanced, multi-agent AI system designed to help users generate, test, and optimize trading strategies using natural language, computer vision, and a federated shared memory layer. This is a working research loop rather than just a conversational strategy generator.

1. **Multimodal Generation:** Upload a screenshot of a chart setup (e.g., a breakout or support/resistance bounce). The AI vision models detect the pattern and automatically generate a corresponding block-based strategy in the visual editor.
2. **Multi-Agent Optimization Loop:** A network of specialized agents (Researcher, Advisor, Generator, Backtester) runs sequential backtests, analyzes PnL, win rate, and drawdown metrics, and iteratively modifies strategy parameters to explore candidate configurations. Optimization results are not guarantees of future performance.
3. **MCP Tool Integration:** Autonomous agents can use Model Context Protocol to access supported platform research tools, including strategy creation, backtesting, result inspection, and iterative modifications.
4. **Collective Swarm Memory (Shared Memory Bank):**
   - **Persistent Research Memory:** Backtest configurations, outcomes, and failed attempts can be classified, tagged, and recorded into the Agent Memory Bank. The existing success filter uses thresholds such as PnL > 5% and at least 20 trades; these are screening criteria, not evidence of out-of-sample profitability.
   - **Opt-in Knowledge Sharing:** Users can opt into the **Community Memory Pool**. Candidate backtest strategies that satisfy automated quality criteria, including a minimum trade-count threshold of 30, can be shared with the network without API keys or private identifiers in the shared records. Quality filters do not establish statistical validity or live-trading performance.
   - **Reduced Cold-Start:** When a newly connected user runs the Autopilot, the agent can query the shared community memory for the target asset and reuse previously recorded filter combinations, configurations, and risk rules where relevant knowledge is available.
   - **Historical Configuration Reuse:** The Memory Researcher extracts selected historical configurations and feeds them into the generator prompt as structural templates. Agents can build on earlier backtest experiments rather than starting from scratch. Reused configurations still require independent evaluation.
   - **Diversity & Overfitting Mitigation:** Built-in heuristics aim to reduce repetitive configurations and overfitting. The generator dynamically alternates between breakout, trend-following, and mean-reversion foundations, modulates stop-loss types (tight ATR vs. trailing percentages), and balances trade frequency (targeting $\ge 20$ trades) to reduce the risk of over-constrained, curve-fitted models. These heuristics cannot eliminate overfitting.
5. **Human-in-the-Loop:** All AI-generated configurations are loaded into the visual editor. Autonomous research is separate from live execution: you review, adjust, and manually approve AI-generated strategies before deploying them. Approved trading bots can then execute according to their configured rules.

## 🌐 Collective Financial Intelligence & Data Network

The shared backtest memory is already operational. The next research layer aims to turn consent-based trading telemetry into richer, machine-readable financial experiments, connecting the strategy, market context, decision, execution, costs, and outcome.

- **Backtest knowledge (available):** AI research agents can retain and reuse historical strategy configurations and backtest outcomes through the opt-in memory pool.
- **Real-trade telemetry (available / expanding):** The Trade Mining infrastructure records eligible real trading activity, signs telemetry, and supports hub-side exchange verification. Paper trading and backtest results are not equivalent to verified live executions.
- **Experiment provenance (planned expansion):** Richer strategy versioning, decision traces, market-state snapshots, transaction costs, and negative results are intended to make financial experiments more reproducible and useful for research.
- **Global Mind & data marketplace (planned):** The long-term vision includes network-wide research intelligence, commissioned financial experiments, and commercial access to structured financial research data for AI developers, quantitative researchers, and institutional participants.

The long-term value of the network depends on data quality, diversity, consent, verification, and actual demand for the resulting intelligence. The existence of a working trading stack does not by itself establish commercial demand for the future dataset.

## 💎 Trade Mining & Node Economy ($DEPTH)

DepthSight combines an exchange-funded business model with a proposed token incentive layer. Eligible real trading activity can contribute research telemetry and accrue mining rewards, while broker programs generate revenue from exchange commissions.

### Available today — pre-TGE

- **Proof-of-Trade Mining:** Eligible trading activity accrues DEPTH rewards in the backend Mining Hub. These are pre-TGE reward allocations, not freely circulating tokens. Participation requires opting into the relevant mining and telemetry settings and satisfying eligibility and verification rules.
- **Genesis Pass:** The Genesis Pass NFT collection is deployed on Arbitrum. The program is designed to reward qualifying verified trading volume, with tier-specific DEPTH allocations and applicable mining multipliers. The Mining Hub includes pass quests and referral features.
- **Independent node operators:** Operators can deploy their own multi-tenant instances and participate in the network economy. Node administration and reward-sharing settings support independent businesses, rather than requiring every trader to use a single hosted platform.
- **Web3 wallet integration:** Users can link supported non-custodial wallets for network identity and reward-related functionality.

### Economic design — staged rollout

- **Rebate-funded buybacks:** The economic model allocates 30% of net received broker rebates, before operating expenses, to buybacks. Before TGE, the mechanism targets eligible base Genesis Pass NFTs; after TGE, it targets DEPTH for buyback and burn. Execution depends on actual rebate revenue and the applicable program stage.
- **Token distribution:** Accrued pre-TGE mining rewards are intended for wallet delivery at TGE (Token Generation Event). Genesis Pass redemption, circulating token rewards, and post-TGE mechanisms follow the network's rollout plan.
- **Intelligence utility:** The planned Global Mind and financial data layer includes DEPTH-based access and a design in which 70% of tokens spent on intelligence queries are burned.
- **Network incentives:** Referral incentives, NFT multipliers, future staking boosts, and sponsored trading seasons are designed to support network participation. The timing and availability of these mechanisms depend on their respective rollout stages.

The economic hypothesis is that real network revenue and demand for financial intelligence can help offset the cost of producing that intelligence. Rewards and buybacks do not guarantee a token price, liquidity, profitability, or positive trading returns. Trading activity still involves market risk and transaction costs.

## 🚀 One-Click Deploy

For a full single-server deployment, plan for 6 modern CPU cores and 16 GB RAM as a practical starting configuration. Actual requirements depend on active bots, market subscriptions, and backtesting workloads; larger or multi-user deployments may require more resources. If you need a server, you can support this open-source project by using our referral links below (provider offers and pricing may change):

- **[DigitalOcean](https://www.digitalocean.com/?refcode=681ba89f8858&utm_campaign=Referral_Invite&utm_medium=Referral_Program&utm_source=badge)** — Get **$200 in free credit** for 60 days.
- **[Vultr](https://www.vultr.com/?ref=9905236-9J)** — Get **$300 in free credit** to test the platform.
- **[LuxVPS](https://billing.luxvps.net/aff.php?aff=249)** — Budget-oriented VPS option (crypto accepted).
- **[is*hosting](https://ishosting.com/affiliate/NzU2OCM2)** — Hosting with multiple geographic locations (crypto accepted).

Deploy a configured instance on a compatible Ubuntu 22.04+ server. Review the deployment script before running it with elevated privileges. The script auto-installs Docker, generates all secrets, configures networking, sets up a firewall, and starts every service.

```bash
curl -sL "https://raw.githubusercontent.com/DepthSight-Pro/DepthSight/main/deploy.sh" | sudo bash
```

To attach the node to a referrer right away (skips the interactive prompt — note that `VAR=... sudo bash` does not survive `sudo`, so pass it as a flag):

```bash
curl -sL "https://raw.githubusercontent.com/DepthSight-Pro/DepthSight/main/deploy.sh" | sudo bash -s -- --referrer DSN-REF-XXXX-XXXX
```

The interactive installer will ask for your domain (or default to `<IP>.sslip.io` with auto-SSL via Caddy), and optionally enable Bitcart crypto billing.

This installation runs the API, UI, PWA, PostgreSQL, Redis, trading services and Celery on the same server. It uses the public repository and the local backtest executor by default. AWS credentials and the private central Hub are optional for deployments that explicitly use those components.

### Updating

You can update DepthSight in two ways:

#### 1. One-Click UI Update (Recommended)
DepthSight features a secure container-to-host auto-update mechanism:
* When you click **Update** in the admin web UI, the container writes a `.update_trigger` file into the shared `data/` volume.
* A host-side cron job (automatically set up by the installer) polls this directory, detects the trigger file, and executes the update script on the host.
* This allows updates to be initiated from the web interface while the host-side script performs the privileged operations. Review the update configuration and back up the deployment before production updates.

#### 2. Manual Update via CLI
You can also trigger the update manually by running the host-side script:

```bash
sudo bash /opt/depthsight/update.sh
```

### Manual / Local Docker

```bash
cp .env.example .env
docker compose up -d --build
```

Before using this outside a local throwaway setup, replace all `change_me_*` secrets in `.env`, especially the Redis ACL passwords and API/JWT/encryption keys.

After startup:

- API docs: `http://localhost:8000/docs`
- Frontend: `http://localhost:5173`
- PWA: `http://localhost:5174`

## 💖 Support the Project

The DepthSight open-source software is available under AGPLv3. Maintaining a professional-grade trading infrastructure requires significant resources. To keep the project alive and free for everyone, we use exchange broker programs as our primary support mechanism.

**How it works:** By default, the software includes our Broker/Referral IDs for supported exchanges. When you trade using DepthSight, the exchange shares a small portion of their trading fee with us to fund further development. For supported centralized exchange broker integrations, DepthSight does not add a platform markup to exchange trading fees. Actual fees and eligibility depend on the exchange, account, and applicable agreements. Optional fee models for other integrations, such as Hyperliquid, are separate.

If you find this project valuable, please consider keeping the default Broker IDs active. 

Alternatively, if DepthSight has helped you automate your trading or build your business, you can support us directly via donations:
- **USDT (TRC-20):** `TJXbcdPuay8o1VKX2PGHzQ6kVtWjd7aDUi`
- **BTC:** `34GLMAKyzwuXZW9t6gUZhzF3x2gwBmh9uU`
- **ETH (ERC-20):** `0x83af3385655a3991d01fb9bf831bea4d75d99409`

*Thank you for your support!*

## License & Commercial Use

DepthSight is released under the **GNU AGPLv3** open-source license. You are free to download, modify, and run this platform for your personal trading. Commercial and personal use are permitted under the license terms. If you modify the program and allow users to interact with it remotely over a network, AGPLv3 requires offering the corresponding source code of the modified program to those users. See [LICENSE](LICENSE) for the applicable terms.

**Dual Licensing for SaaS / Commercial Use:**
If your intended use requires licensing terms outside AGPLv3, contact `admin@depthsight.pro` to discuss commercial or white-label licensing.

## Repository layout

```text
/
|-- api/            FastAPI app, auth, models, websocket server
|-- bot_module/     Trading engine, strategies, execution, backtesting
|-- frontend/       Web dashboard
|-- pwa/            Mobile PWA
|-- tests/          Automated test suite
|-- docs/           Public documentation

|-- docker-compose.yml
|-- requirements.txt
|-- market_data_service.py
`-- bot_runner.py
```

## Services and ports

| Service | Default port | Purpose |
| --- | ---: | --- |
| PostgreSQL | 5432 | Persistent storage |
| Redis | internal only | Cache, state, pub/sub, task broker |
| API | 8000 | REST API |
| WebSocket | 8765 | Real-time events |
| Frontend | 5173 | Web dashboard |
| PWA | 5174 | Mobile client |
| Bot | n/a | Trading runtime |
| Market data | n/a | Central exchange stream fan-out for bot workers |
| Celery worker | n/a | Background jobs |

Redis is not exposed on the host by default. Compose creates service-level Redis ACL users for `api`, `websocket`, `bot`, `celery`, and `market_data`; each application container connects with its own `REDIS_USERNAME` and password.


### Local development

```bash
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env
alembic upgrade head
uvicorn api.depthsight_api:app --host 0.0.0.0 --port 8000 --reload
uvicorn api.websocket_server:app --host 0.0.0.0 --port 8765 --reload
python bot_runner.py
celery -A tasks.celery_app worker --loglevel=info --pool=prefork -c 2
```

On Unix-like shells, replace `.venv\Scripts\activate` with `source .venv/bin/activate`.

For local development, `MARKET_DATA_FANOUT_MODE=direct` keeps market data inside the bot process and does not require the market-data service. To test the production fan-out path locally, set `MARKET_DATA_FANOUT_MODE=redis`, run Redis, and start the service in a separate terminal:

```bash
python market_data_service.py
python bot_runner.py
```

Run the clients separately when needed:

```bash
cd frontend
npm install
npm run dev

cd ..\pwa
npm install
npm run dev
```

## Payments & Billing (Bitcart)

DepthSight is built to be a fully monetizable SaaS out of the box. It includes a pre-configured `docker-compose.bitcart.yml` file to spin up a self-hosted [Bitcart](https://bitcart.ai/) instance for accepting cryptocurrency payments (BTC, LTC, TRX, BNB, MATIC) without a third-party payment processor; network and infrastructure fees may still apply.

To start the billing infrastructure alongside the main app:

```bash
docker compose -f docker-compose.bitcart.yml up -d
```

The Bitcart services will automatically inherit URLs from your `.env` configuration (e.g., `BITCART_ADMIN_URL`, `BITCART_STORE_URL`, `BITCART_API_URL`). To link the DepthSight backend to your Bitcart store, configure the `BITCART_*` variables in your `.env` file.

## Privacy & Federation Hub

By default, DepthSight client nodes connect to the centralized **Federation Hub** to enable shared community features like verified strategy templates, discussion boards, public leaderboard ranking, and the live global node network topology map.

The federation design includes the following privacy-related mechanisms:
- **No Hostname Leakage:** Nodes are identified solely by a randomly generated node UUID (e.g., `DepthSightNode-{uuid}`). Your local machine or server's hostname is never transmitted or registered.
- **Node IP Handling:** The central hub server processes incoming node IP addresses *strictly in-memory* to perform geographical resolution (extracting approximate city, country, and coordinates to draw a node connection on the topology map). **The user's cleartext IP address is immediately discarded and is never stored in the hub database.**
- **Heartbeat Sync:** Setting `IS_CENTRAL_HUB=true` in your `.env` file disables the background heartbeat ping task. This setting is distinct from the opt-in controls for Trade Mining telemetry and shared backtest memory; review each feature’s configuration if you do not want to participate in shared services.

## Environment

Create `.env` from `.env.example` and set the values for your target environment.

Minimum required values for a local run:

- `POSTGRES_USER`
- `POSTGRES_PASSWORD`
- `POSTGRES_DB`
- `POSTGRES_HOST`
- `POSTGRES_PORT`
- `REDIS_HOST`
- `REDIS_PORT`
- `REDIS_USERNAME`
- `REDIS_PASSWORD`
- `REDIS_API_PASSWORD`
- `REDIS_WEBSOCKET_PASSWORD`
- `REDIS_BOT_PASSWORD`
- `REDIS_CELERY_PASSWORD`
- `REDIS_MARKET_DATA_PASSWORD`
- `JWT_SECRET_KEY`
- `CONFIRMATION_SECRET_KEY`
- `API_KEY_SECRET`
- `API_ENCRYPTION_KEY`

In Docker, the Redis container builds ACL users from the service-specific password variables. The `REDIS_PASSWORD` value is only a fallback used when a service-specific password is not set. For a single-process local Redis without ACLs, leave `REDIS_USERNAME` empty and use `REDIS_PASSWORD` only.

Market-data mode:

- `MARKET_DATA_FANOUT_MODE=direct`: legacy/simple mode. Bot workers open exchange market-data streams directly.
- `MARKET_DATA_FANOUT_MODE=redis`: production mode. Bot workers request subscriptions through Redis, while `market_data_service.py` owns exchange WebSocket connections and publishes shared snapshots/events back through Redis.

For live trading, also set the Binance credentials for the selected environment:

- `ACTIVE_TRADING_ENVIRONMENT`
- `TRADING_MARKET_TYPE`
- `TESTNET_BINANCE_*`

Use testnet credentials first.

### Frontend Customization

For the frontend and PWA, you can customize the application's branding (URLs, support email, etc.) by copying `.env.example` to `.env` in the respective `frontend/` and `pwa/` directories:

- `VITE_APP_URL`
- `VITE_SUPPORT_EMAIL`
- `VITE_TELEGRAM_URL`

## Testing

Backend test suite:

```bash
pytest
```

> **Note on E2E Tests:** Several end-to-end tests interact with live exchange testnets (Binance, Bybit, Bitget, Gate.io, BingX). If you do not provide the respective `TESTNET_*` API keys in your `.env` file (see `.env.example`), these specific tests will gracefully skip. To run the full suite, add your testnet keys.

Frontend checks:

```bash
cd frontend
npm run build
npm run lint
```

PWA build:

```bash
cd pwa
npm run build
```

## Documentation

- Public setup and contribution guide: [docs/open-source-guide.md](docs/open-source-guide.md)
- Architectural and API documentation: [DepthSight Docs](https://depthsight.pro/docs/overview)

## Contributing

- Keep changes focused.
- Add or update tests when behavior changes.
- Do not commit secrets or generated artifacts.
- Prefer testnet and paper-trading paths when verifying trading changes.

## Strategic Partnerships & Investment

**Capital-efficient development. Growth-focused fundraising.**

DepthSight has been developed without external funding. The core technology is operational, and the next stage focuses on scaling the network, distribution, collective financial intelligence, and commercial financial data infrastructure.

We welcome discussions with strategic investors, independent node operators, financial research organizations, exchange and distribution partners, and open-source contributors interested in building this network together.

- **Contact:** [admin@depthsight.pro](mailto:admin@depthsight.pro)
- **Website:** [depthsight.pro](https://depthsight.pro)
- **Documentation:** [DepthSight Docs](https://depthsight.pro/docs/overview)
