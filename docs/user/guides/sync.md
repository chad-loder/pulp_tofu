# Sync Providers Ahead of Use

A sync fetches the providers you choose into a new repository version, before any
client asks for them. Registries publish no list of all their providers, so a sync
needs each provider named: either in the sync request, or in the remote's `includes`.

To fetch the two newest releases of `hashicorp/aws` and version 3.7.2 of
`hashicorp/random`, for two platforms:

=== "pulp-cli"

    ```bash
    pulp tofu repository sync --name providers --remote opentofu \
      --provider hashicorp/aws --latest 2 --provider hashicorp/random@3.7.2 \
      --platform linux_amd64 --platform darwin_arm64
    ```

=== "REST API"

    ```bash
    curl -u admin --json '{
      "remote": "<remote pulp_href>",
      "providers": [
        {"namespace": "hashicorp", "type": "aws", "latest": 2},
        {"namespace": "hashicorp", "type": "random", "versions": ["3.7.2"]}
      ],
      "platforms": ["linux_amd64", "darwin_arm64"]
    }' "$PULP/pulp/api/v3/repositories/tofu/tofu/<repository id>/sync/"
    ```

| field (CLI option) | meaning |
| --- | --- |
| `providers[].versions` (`--provider ns/type@v1,v2`) | Exact versions to fetch. When empty, the sync takes the newest releases. |
| `providers[].latest` (`--latest`) | How many of the newest releases to fetch when you name no versions. Default 1. The sync skips pre-releases. |
| `platforms` (`--platform`) | The `os_arch` platforms to fetch archives for. When empty, the sync fetches all. |
| `mirror` (`--mirror`) | When `true`, the sync removes every provider it did not select from the repository. |

The remote's [`includes` and `excludes`](site:pulp_tofu/docs/user/guides/mirror/#limit-what-the-remote-fetches)
apply: `latest` counts only the releases they admit, and naming a provider or version
they exclude fails the sync.

The sync verifies the `SHA256SUMS` signature of every version it selects. The remote's
policy decides when the archives download:

- `immediate`: during the sync, and Pulp records their `h1:` hashes.
- `on_demand`: the first time a client asks for each one.

## Sync what the remote's includes name

To keep the list of providers on the remote, write one include per provider and sync
without naming any:

=== "pulp-cli"

    ```bash
    pulp tofu remote update --name opentofu \
      --include "registry.opentofu.org/hashicorp/aws 6.21.0" \
      --include "registry.opentofu.org/hashicorp/aws 5.100.0" \
      --include "registry.opentofu.org/hashicorp/random ~> 3.7"
    pulp tofu repository sync --name providers --remote opentofu
    ```

=== "REST API"

    ```bash
    curl -u admin --json '{"remote": "<remote pulp_href>"}' \
      "$PULP/pulp/api/v3/repositories/tofu/tofu/<repository id>/sync/"
    ```

Each include selects the newest version it admits, as `tofu providers mirror` selects
the newest version a configuration's constraints allow. An include without constraints
selects the newest release. To keep several versions, write an include for each, for
example one per `version` in your lock files. Excludes still apply, and `platforms` and
`mirror` work as above.

Every include for the remote's registry must name one provider: an include such as
`registry.opentofu.org/hashicorp/*` can filter what clients pull through, but Pulp
can't enumerate it, so the sync request is refused. Includes for other registries are
ignored. The includes drive a sync only when the request names no providers and no
modules; a request that names any syncs only what it names.

## Serve only synced providers

A distribution with a remote pulls through any provider the remote's `includes` and
`excludes` allow. To serve only the providers and versions a sync selected, serve the
repository through a distribution that has no remote:

=== "pulp-cli"

    ```bash
    pulp tofu distribution create --name tofu-offline --base-path tofu-offline \
      --repository providers
    ```

=== "REST API"

    ```bash
    curl -u admin --json '{
      "name": "tofu-offline",
      "base_path": "tofu-offline",
      "repository": "<repository pulp_href>"
    }' "$PULP/pulp/api/v3/distributions/tofu/tofu/"
    ```

This distribution lists only the versions in the repository and never contacts the
registry for metadata. The sync's remote policy decides where archives come from:

- `immediate`: Pulp already stores every archive, so the distribution works offline.
- `on_demand` or `streamed`: the first request for an archive downloads it from the
  URL the sync recorded, using the sync's remote or another remote that offered the
  same archive, and checks it against the signed digest. If the sync's remote is
  deleted, archives Pulp hasn't stored return 404. Archives for platforms the sync
  skipped return 404, even when another distribution has stored them.

Sync again to admit new versions. Each sync adds to the repository unless it runs with
`mirror`.

## Sync modules

A sync can also fetch modules. Pulp downloads each module version from where its
author hosts it, usually GitHub, keeps a copy, and serves that copy to OpenTofu.

To fetch the two newest versions of `cloudposse/label/null`:

=== "pulp-cli"

    ```bash
    pulp tofu repository sync --name modules --remote opentofu \
      --module cloudposse/label/null --latest 2
    ```

=== "REST API"

    ```bash
    curl -u admin --json '{
      "remote": "<remote pulp_href>",
      "modules": [{"namespace": "cloudposse", "name": "label", "system": "null", "latest": 2}]
    }' "$PULP/pulp/api/v3/repositories/tofu/tofu/<repository id>/sync/"
    ```

To serve the modules under Pulp's hostname, create a namespace and set its
`content_hostname` to the registry's hostname, as for synced providers. OpenTofu then
installs `pulp.example/cloudposse/label/null`.

| source | supported |
| --- | --- |
| `git::https://...` on any host: GitHub, GitLab, Forgejo, Gitea | yes, with `//subdir` and `?ref=` |
| `github.com/...` and `gitlab.com/...` shorthand | yes |
| HTTPS `.tar.gz`, `.tgz` or `.zip` archives, or `?archive=` | yes |
| git over SSH, `s3::`, `gcs::`, `hg::` | no |
| repositories or archives that need credentials | no |

Git uses the remote's `ca_cert` and proxy settings. Packing is deterministic: the same
commit always produces the same package digest, so Pulp never fetches a version it
already holds. Only a sync fetches modules. Pulp does not pull modules through on
demand.
