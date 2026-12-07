# Developing pulp_tofu

The repository follows [plugin_template](https://github.com/pulp/plugin_template). CI
runs the functional tests on the template's harness, in `.ci/ansible` and
`.github/workflows/scripts`, and [oci-env](https://github.com/pulp/oci_env) runs the same
tests locally. The workflows are this repository's own. Do not run
`plugin-template --github` here, because it overwrites them.

## Supported pulpcore releases

The plugin supports pulpcore 3.105 up to, but not including, 3.130. CI runs the functional
tests on both ends of that range and on 3.118:

| functional test run | pulpcore it installs |
| --- | --- |
| oldest pulpcore and dependencies | the newest 3.105 patch release, with the plugin's other dependencies at their lower bounds |
| pulpcore 3.118 | the newest 3.118 patch release |
| newest pulpcore, S3 storage, Azure storage | the newest release |
| pulpcore main | the `main` branch, every night. A failure here does not fail CI. |

pulpcore 3.105 lacks some of the newer plugin API. Before you use a pulpcore function,
check that 3.105 has it.

## CI's locked requirements

CI installs its own tools from the hash-locked files in `.github/requirements`. To update
one, run the command in its header. After you change a dependency in `pyproject.toml`,
update `dev.txt`.

## Checks without Pulp

`uv sync` installs the `lint` and `test` dependency groups from `pyproject.toml`.

| command | checks |
| --- | --- |
| `uv run ruff check` and `uv run ruff format --check` | lint and formatting |
| `PYTHONPATH=dev uv run mypy pulp_tofu/app pulp_tofu/tests/unit dev` | strict typing, configured in `pyproject.toml` |
| `uv run pyright pulp_tofu/app pulp_tofu/tests/unit dev` | strict typing, configured in `pyrightconfig.json` |
| `uv run pytest pulp_tofu/tests/unit` | unit tests |

CI runs the same checks. The type checks skip the functional tests, which import generated
bindings.

`dev/pulp_dev_settings.py` lets the Django mypy plugin load pulpcore's settings
outside a deployment.

## Functional tests

As in CI, the functional tests run inside the Pulp container, as the `pulp` user. They
expect this setup:

- pulpcore's fixtures reach Pulp at `API_PROTOCOL://API_HOST:API_PORT`, as
  `ADMIN_USERNAME` with `ADMIN_PASSWORD`.
- Pulp's webserver certificate is in certifi's bundle, and the generated bindings trust
  it too.
- `pulpcore-manager` is available, to register the signing service the publish tests
  use.
- Pulp's settings have `TOFU_REGISTRY_ENABLED = True` and
  `TOFU_REGISTRY_HOSTNAME = "pulp.test"`. `template_config.yml` sets both for CI.

`test_tofu_init.py` runs the OpenTofu 1.12.5 release binary against Pulp, both as a
network mirror and as a registry. The test downloads the binary from GitHub and checks
its SHA-256, and it reaches registry.opentofu.org and github.com. OpenTofu needs a
dotted registry hostname, so a proxy in the test process answers
`CONNECT pulp.test:443` with its own certificate and relays to Pulp.

Tests marked `parallel` run across pytest-xdist workers. The rest run after them, in
one process:

```sh
pytest -r sx --timeout=300 --pyargs pulp_tofu.tests.functional -m parallel -n 8
pytest -r sx --timeout=300 --pyargs pulp_tofu.tests.functional -m "not parallel"
```

Most tests are parallel-safe. Each one uses its own remote, repository, distribution and
provider type, and each worker runs its own fake registry. The `tofu init` tests are the
exception: the registry namespaces they serve, `hashicorp` and `cloudposse`, are global.

The fake registry, `pulp_tofu/tests/functional/fake_registry.py`, signs its own
providers. It can truncate, corrupt, stall or refuse responses. It can also reap idle
connections by closing them, resetting them or silently dropping them.

### With oci-env

With `oci_env`, `pulpcore` and this repository checked out side by side as
`pulp_tofu`, a `compose.env` like this serves Pulp over HTTPS as `pulp`:

```sh
COMPOSE_BINARY=docker
DEV_SOURCE_PATH=pulpcore:pulp_tofu
API_PROTOCOL=https
API_HOST=pulp
API_PORT=5443
NGINX_PORT=5001
NGINX_SSL_PORT=5443
PULP_HTTPS=true
PULP_SECRET_KEY=<random>
PULP_TOFU_REGISTRY_ENABLED=true
PULP_TOFU_REGISTRY_HOSTNAME=pulp.test
SSL_CERT_FILE=/usr/local/lib/python3.12/site-packages/certifi/cacert.pem
```

`SSL_CERT_FILE` points the bindings at certifi's bundle. After `oci-env compose up`,
add Pulp's certificate to that bundle, as CI does:

```sh
oci-env exec sh -c 'cat /etc/pulp/certs/pulp_webserver.crt >> "$(python3 -c "import certifi; print(certifi.where())")"'
```

`oci-env generate-client` fetches the API schema from the host, where the name `pulp`
does not resolve. Generate the bindings as CI does instead:

1. Inside the container, write the schema with
   `pulpcore-manager openapi --bindings --component tofu`.
2. Generate the client with
   [pulp-openapi-generator](https://github.com/pulp/pulp-openapi-generator)'s
   `gen-client.sh`.
3. Install it in the container, together with `pulpcore-client` at the running pulpcore
   version.

Then run the tests:

```sh
oci-env test -i -p pulp_tofu functional -- --timeout=300 -m parallel -n 8
oci-env test -p pulp_tofu functional -- --timeout=300 -m "not parallel"
```

CI also runs the suite on object storage:

- The `s3` scenario stores content in [RustFS](https://github.com/rustfs/rustfs), with
  domains enabled and the API under `/rerouted/djnd/`.
- The `azure` scenario stores content in Azurite, with domains enabled.

To run the `s3` scenario in oci-env, add to `compose.env`:

```sh
COMPOSE_PROFILE=s3_storage
PULP_DOMAIN_ENABLED=true
PULP_API_ROOT=/rerouted/djnd/
```

With domains enabled, the published bindings do not work. Generate both pulpcore's and
pulp_tofu's bindings from that server, as above.

The API and content servers reload when the checkout changes. After you change task
code, restart the workers with `oci-env prestart`.
