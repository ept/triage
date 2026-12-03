#!/bin/sh
# Runs the local LLM server inside a macOS sandbox (see llama-server.sb).
#
#   run-llm.sh <model.gguf> [port]
#
# The API key is the one stored with `triage secret llm-api-key`: it is read from the macOS
# Keychain (macOS may ask you to allow that), unless the environment variable
# TRIAGE_LLM_API_KEY is set. Tell the host tool the port with `triage init --llm-port`.
#
# The Email Triage application (the wrapper) starts the server by itself, in the same sandbox
# and with the same options (wrapper/src/model.rs; a test there compares the options with the
# ones below, so change both together). This script is for `triage up`, and for trying a model.
#
# The sandbox has no network. The server listens on a Unix socket in a directory that is made
# for this run, and `triage model-server` listens on the port (on 127.0.0.1 only) and passes
# each connection on to the socket. So the `triage` command must be installed, and from the
# same reviewed copy as this script.
#
# Part of the trusted base. Tried on macOS 27.2 with llama.cpp build 12774 (December 2026): the
# server starts, answers, and runs at the speed it has without a sandbox. See the profile for
# what is known about it. Some of what the sandbox has refused a server is in the system's log:
#   /usr/bin/log show --last 15m --predicate 'subsystem == "com.apple.sandbox.reporting" AND eventMessage CONTAINS "llama-server"'
# The log is not a complete record (refusals that certainly happened were missing from it), so
# when a server does not run, read its own output as well.
set -eu

model=${1:?usage: run-llm.sh <model.gguf> [port]}
port=${2:-8012}
if [ -z "${TRIAGE_LLM_API_KEY:-}" ]; then
    # Service and account names are those of the host tool (host/src/secrets.rs).
    TRIAGE_LLM_API_KEY=$(security find-generic-password -s email-triage -a llm-api-key -w) || {
        echo "no API key found in the Keychain; store one with: triage secret llm-api-key" >&2
        exit 1
    }
fi
[ -f "$model" ] || { echo "$model: no such file" >&2; exit 1; }

here=$(cd "$(dirname "$0")" && pwd)
relay=$(command -v triage) || { echo "the triage command was not found (see README.md); it passes connections on to the server" >&2; exit 1; }
server=$(command -v llama-server) || { echo "llama-server not found (brew install llama.cpp)" >&2; exit 1; }
# The sandbox profile needs real paths, without symbolic links.
server=$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$server")
model=$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$model")
model_dir=$(dirname "$model")

# A directory that only you can enter, in a place where the sandbox lets the server make a
# file (and with a real path, without symbolic links). It is removed when the server ends.
socket_dir=$(mktemp -d /private/tmp/triage-llm.XXXXXXXX)
socket="$socket_dir/llm.sock"
trap 'rm -rf "$socket_dir"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# --host <socket>: listen on this Unix socket, and on no port. (The server takes a path that
#   ends in .sock for a socket.) The sandbox allows nothing else.
# --jinja: use the model's chat template, which is what makes tool calls work.
# --offline: never download anything.
# --no-webui: only the API is needed.
# --cache-ram: the server keeps the state of earlier prompts in memory to answer faster, by
#   default up to 8 GB on top of the model itself. Limit that to 2 GB.
# The key is passed through the environment, so that it does not show up in the process list.
# Not `exec`: the directory is to be removed afterwards.
export LLAMA_API_KEY="$TRIAGE_LLM_API_KEY"
"$relay" model-server "$port" "$socket" -- \
    sandbox-exec \
    -D "SOCKET=$socket" \
    -D "MODEL_DIR=$model_dir" \
    -D "SERVER=$server" \
    -f "$here/llama-server.sb" \
    "$server" \
    --model "$model" \
    --host "$socket" \
    --jinja --offline --no-webui \
    --ctx-size 16384 --cache-ram 2048
