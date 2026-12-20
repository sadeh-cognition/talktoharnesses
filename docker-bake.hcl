// Bake definition for the tth-<kind> split service images.
//
//   docker buildx bake            # all eight, in parallel (run from the repo root)
//   docker buildx bake claude     # one kind
//
// deploy/build-splits.sh wraps this and fills in TAG/HOST_UID/HOST_GID; the proxy's
// on-demand build (remote/docker_ops.build_image) runs the same target. The file
// lives at the repo root so every context path stays below the working directory
// (bake refuses parent-directory contexts without --allow=fs.read).

variable "TAG" { default = "latest" }
variable "HOST_UID" { default = "1000" }
variable "HOST_GID" { default = "1000" }
variable "GHA_CACHE" { default = "0" }

group "default" {
  targets = ["split", "gateway"]
}

target "split" {
  name     = kind
  matrix   = { kind = ["grok", "cursor", "codex", "claude", "opencode", "prime-agent", "muse", "antigravity", "harness"] }
  context  = "tth-${kind}"
  tags     = ["tth-${kind}:${TAG}"]
  args     = { UID = HOST_UID, GID = HOST_GID }
  contexts = { tth_types = "tth-types" }
  // Lets the proxy remove the untagged images a rebuild leaves behind
  // (remote/custom_images.collect_garbage).
  labels     = { "tth.image" = "base" }
  cache-from = GHA_CACHE == "1" ? ["type=gha,scope=tth-${kind}"] : []
  cache-to   = GHA_CACHE == "1" ? ["type=gha,mode=max,scope=tth-${kind}"] : []
}


target "gateway" {
  context    = "."
  dockerfile = "deploy/gateway.Dockerfile"
  tags       = ["tth-policy-gateway:${TAG}"]
  args       = { UID = HOST_UID, GID = HOST_GID }
  labels     = { "tth.image" = "gateway" }
  cache-from = GHA_CACHE == "1" ? ["type=gha,scope=tth-gateway"] : []
  cache-to   = GHA_CACHE == "1" ? ["type=gha,mode=max,scope=tth-gateway"] : []
}

// The proxy itself as a container (deploy/proxy.Dockerfile, see deploy/README.md),
// which deploy/run-proxy.sh and the live gates build. Not in the default group,
// which builds the sandbox images.
//   TAG=v1 docker buildx bake proxy
target "proxy" {
  context    = "."
  dockerfile = "deploy/proxy.Dockerfile"
  tags       = ["tth-proxy:${TAG}"]
  cache-from = GHA_CACHE == "1" ? ["type=gha,scope=tth-proxy"] : []
  cache-to   = GHA_CACHE == "1" ? ["type=gha,mode=max,scope=tth-proxy"] : []
}
