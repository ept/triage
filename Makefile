# Builds everything of Email Triage that is built on the Mac itself, with one command:
#
#     make            builds everything and installs nothing
#     make install    builds and installs everything; start the application again afterwards
#
# Run it in the reviewed copy of the repository only (README.md, "Two copies of the
# repository"), and after each change that you have reviewed there. It runs on your Mac with
# your rights, as does what it builds, so it is part of the trusted base like `trusted/`:
# read a change to this file before you run it.
#
# What there is to build, and what `make install` does with it:
#
#   the `triage` command      trusted/host           installed with `cargo install`
#   the gateway image         trusted/gateway        built and tagged by `triage build-gateway`
#   the coding sandbox image  coding/Dockerfile      built and tagged
#   the application           trusted/wrapper        "Email Triage.app", made by make-app.sh
#
# The app that runs in the email sandbox (`app/`) is not built here: the host tool builds it
# from what is committed in the working copy, each time everything is started. Nothing is
# built again that has not changed (Cargo and Docker see to that), so `make install` is safe
# to run when in doubt. The images need Docker to be running.
#
# Written for the `make` that macOS has (GNU Make 3.81).

SHELL = /bin/sh
CARGO = cargo
DOCKER = docker
# Where "Email Triage.app" goes.
APPLICATIONS = $(HOME)/Applications

# The name under which the host tool looks for the coding sandbox image, from its source, so
# that the two cannot come to differ.
CODING_IMAGE := $(shell sed -n 's/^pub const CODING_IMAGE: &str = "\(.*\)";$$/\1/p' trusted/host/src/sandbox.rs)

# One thing after the other, also with `make -j`: what is printed stays readable, and the
# steps of `make install` happen in the order in which they are written.
.NOTPARALLEL:
.PHONY: build install help triage gateway coding wrapper \
	install-triage install-gateway install-coding install-app \
	reviewed-copy docker-running on-a-mac

build: reviewed-copy triage wrapper gateway coding
	@echo
	@echo "Everything is built. Nothing was installed: \`make install\` does that."

# Everything is built before anything is installed, so that a part that does not build
# leaves all of them as they were. The application comes first: its self-test is the step
# that can still fail then.
install: on-a-mac reviewed-copy docker-running triage wrapper gateway coding \
		install-app install-triage install-gateway install-coding
	@echo
	@echo "Everything is installed. What is running now is still what it was before:"
	@echo "quit Email Triage (or stop \`triage up\`) and start it again."
	@test -f "$${TRIAGE_HOME:-$$HOME/.triage}/host.json" \
	    || echo "Not set up yet: go on with \`triage init\` (README.md, \"Setting it up\")."

help:
	@sed -n '1,/^$$/s/^# \{0,1\}//p' Makefile

# --- Building -------------------------------------------------------------------------------

triage:
	cd trusted && $(CARGO) build --release --locked -p triage-host

wrapper:
	cd trusted/wrapper && $(CARGO) build --release --locked

# Without a tag, an image that is built replaces nothing: the containers are started from
# the tagged ones. What was built stays in Docker's cache, so installing takes a moment.
gateway: docker-running
	$(DOCKER) build --file trusted/docker/gateway.Dockerfile trusted

coding: docker-running
	$(DOCKER) build coding

# --- Installing -----------------------------------------------------------------------------

# Also the `email-triage` command, if Cargo has installed one before, so that no old one
# stays behind. The application does not need it.
install-triage:
	$(CARGO) install --locked --path trusted/host
	@if $(CARGO) install --list | grep -q '^triage-wrapper '; then \
	    echo "$(CARGO) install --locked --path trusted/wrapper"; \
	    $(CARGO) install --locked --path trusted/wrapper; \
	fi

# The host tool that was just built builds the image, from the source that it was built from.
install-gateway: docker-running
	cd trusted && $(CARGO) run --release --locked -p triage-host -- build-gateway

install-coding: docker-running
	@test -n "$(CODING_IMAGE)" || { \
	    echo "The name of the coding sandbox image was not found in trusted/host/src/sandbox.rs." >&2; \
	    exit 1; }
	$(DOCKER) build --tag "$(CODING_IMAGE)" coding

# Builds the wrapper, runs its self-test (two windows may open and close by themselves, for
# about a minute) and replaces the application only if that passes.
install-app:
	cd trusted/wrapper && ./make-app.sh "$(APPLICATIONS)"

# --- Checks before anything is done -----------------------------------------------------------

# The copy that the coding agent works in is the one that `triage init --repo` was given.
# Nothing may be built there on the Mac: its build scripts, and this file, are the agent's.
# (A check for a mistake, not a protection: there, this file could say anything.)
reviewed-copy:
	@settings="$${TRIAGE_HOME:-$$HOME/.triage}/host.json"; \
	if [ -f "$$settings" ] && grep -qF "\"repo\": \"$(CURDIR)\"" "$$settings"; then \
	    echo "$(CURDIR) is the copy that the coding agent works in." >&2; \
	    echo "Build in the reviewed copy instead (README.md, \"Two copies of the repository\")." >&2; \
	    exit 1; \
	fi

docker-running:
	@$(DOCKER) info >/dev/null 2>&1 || { \
	    echo "Docker is not running (or not installed). Start Docker Desktop and try again." >&2; \
	    exit 1; }

on-a-mac:
	@test "$$(uname)" = Darwin || { \
	    echo "\`make install\` installs on a Mac. Here, \`make\` builds what can be built." >&2; \
	    exit 1; }
