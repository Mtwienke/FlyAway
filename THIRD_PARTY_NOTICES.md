# Third-party notices

FlyAway integrates the following projects and services. Their respective owners retain their rights. Component licences do not grant rights to redistribute provider responses, branding or private data.

| Component | Use | Upstream terms |
|---|---|---|
| [OurAirports](https://ourairports.com/data/) | Airport catalogue, filtered to CN, HK and DE; [source revision](https://github.com/davidmegginson/ourairports-data/tree/f40eed21eb19af61b02a06d3b210300ab044ace8) | Public domain, published without a warranty of accuracy |
| [n8n](https://github.com/n8n-io/n8n) | Self-hosted workflow engine and editor | [Sustainable Use License and upstream licensing terms](https://docs.n8n.io/sustainable-use-license/) |
| [Fast Flights](https://github.com/AWeirdDev/flights) | Unofficial flight search query builder and HTTP transport | [MIT](https://github.com/AWeirdDev/flights/blob/v3.1.0/LICENSE) |
| [FastAPI](https://github.com/fastapi/fastapi), [Pydantic](https://github.com/pydantic/pydantic) | API and validation | MIT |
| [Uvicorn](https://github.com/Kludex/uvicorn), [HTTPX](https://github.com/encode/httpx) | ASGI server and HTTP client | BSD-3-Clause |
| [Playwright for Python](https://github.com/microsoft/playwright-python) | Optional local Chrome bridge | Apache-2.0 |
| [SQLite](https://sqlite.org/copyright.html) | Embedded database | Public domain |
| [Streamlit](https://github.com/streamlit/streamlit), [pandas](https://github.com/pandas-dev/pandas), [Plotly.py](https://github.com/plotly/plotly.py) | Dashboard, data processing and visualisation | Apache-2.0, BSD-3-Clause, MIT respectively |
| [Mailpit](https://github.com/axllent/mailpit) | Local SMTP capture in the demo | MIT |

The [worker](requirements.txt), [optional browser](requirements-browser.txt), [dashboard](analytics/requirements.txt) and [demo stack](compose.demo.yaml) specify their dependencies. Third-party packages and container images are obtained from their respective distributors. The included screenshots and walkthrough show those applications in use with generated data.

Google Flights, Chrome, Aviasales and Travelpayouts are third-party products. FlyAway is an independent project. The [Aviasales Data API](https://support.travelpayouts.com/hc/en-us/articles/203956163-Aviasales-Data-API) provides cached price indications subject to the applicable program terms. See the [provider research](docs/provider.md) and [source limitations](docs/multi-provider.md#aviasales-source-limits).
