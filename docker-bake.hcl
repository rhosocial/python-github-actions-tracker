# Multi-arch build definition for the GitHub Actions Tracker image.
#
# `docker buildx bake` builds every platform of the default target and (with
# --push) publishes one manifest list. The platform list mirrors
# python:3.15-slim exactly -- amd64, arm64, armv7, armv5, 386, ppc64le,
# riscv64, s390x -- because that is what the base image supports.
#
# The default target covers the two production platforms; build the full set
# with `docker buildx bake github-actions-tracker-all` (the exotic ones compile under
# emulation and take a while).

variable "TAG" {
  default = "github-actions-tracker:local"
}

variable "REGISTRY" {
  default = ""
}

# The sibling sources, mounted as the Dockerfile's named contexts. CI points
# these at the checkouts under ./siblings; a local build points them at the
# worktrees it wants that image to contain.
#
# The core and Postgres defaults are the feature pair
# (both feature/backend-suggestions): the core's
# renamed mixins and per-operation ALTER answers require that backend branch.
# mcpserver / agentplane follow main.
variable "AGENTPLANE_CONTEXT" {
  default = "../python-agentplane"
}

variable "ACTIVERECORD_CONTEXT" {
  default = "../python-activerecord"
}

variable "ACTIVERECORD_POSTGRES_CONTEXT" {
  default = "../python-activerecord-postgres"
}

variable "MCPSERVER_CONTEXT" {
  default = "../python-mcpserver"
}

group "default" {
  targets = ["github-actions-tracker"]
}

function "tag" {
  params = [name]
  result = REGISTRY == "" ? "${name}:${TAG}" : "${REGISTRY}/${name}:${TAG}"
}

target "github-actions-tracker" {
  dockerfile = "Dockerfile"
  contexts = {
    agentplane           = AGENTPLANE_CONTEXT
    activerecord         = ACTIVERECORD_CONTEXT
    activerecord-postgres = ACTIVERECORD_POSTGRES_CONTEXT
    mcpserver            = MCPSERVER_CONTEXT
  }
  platforms  = ["linux/amd64", "linux/arm64/v8"]
  tags       = [tag("github-actions-tracker")]
}

target "github-actions-tracker-all" {
  inherits = ["github-actions-tracker"]
  platforms = [
    "linux/amd64",
    "linux/arm64/v8",
    "linux/arm/v7",
    "linux/arm/v5",
    "linux/386",
    "linux/ppc64le",
    "linux/riscv64",
    "linux/s390x",
  ]
}
