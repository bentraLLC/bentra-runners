"""Which form answers and runtime variables may become step env vars (audit C1)."""
import re

# Form answers and runtime variables are chosen by whoever submits or triggers the run, so they
# become env vars only under a plain identifier that no shell, loader, interpreter, package
# manager or the runner itself reads (BASH_ENV, LD_PRELOAD, PYTHONPATH, PIP_INDEX_URL ...).
# They stay readable in bento_inputs.json either way. A denylist can't be complete: Bento
# storing only declared answers is the primary control, this is the second.
_INPUT_ENV_NAME = re.compile(r"[A-Z_][A-Z0-9_]*")
# Exact names some shell, loader, interpreter, tool or the runner reads. Ordinary ids such as
# ENV, USER, LANG, NODE_COUNT, GIT_BRANCH or AWS_REGION stay allowed.
_INPUT_ENV_DENYLIST = frozenset({
    # shell, libc, loader
    "PATH", "IFS", "HOME", "SHELL", "PWD", "OLDPWD", "CDPATH", "PS4", "PROMPT_COMMAND",
    "SHELLOPTS", "BASHOPTS", "GLOBIGNORE", "HISTFILE", "TMPDIR", "ZDOTDIR", "INPUTRC",
    "MAILPATH", "FCEDIT", "EDITOR", "VISUAL", "PAGER", "MANPAGER", "BROWSER",
    "GCONV_PATH", "LOCPATH", "NLSPATH", "GLIBC_TUNABLES", "HOSTALIASES", "RES_OPTIONS",
    "LOCALDOMAIN",
    # interpreters
    "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONUSERBASE", "PYTHONINSPECT",
    "PYTHONEXECUTABLE", "PYTHONWARNINGS", "PYTHONBREAKPOINT", "PYTHONPLATLIBDIR",
    "PYTHONSAFEPATH", "PYTHONNOUSERSITE", "VIRTUAL_ENV",
    "NODE_OPTIONS", "NODE_PATH", "NODE_EXTRA_CA_CERTS", "NODE_TLS_REJECT_UNAUTHORIZED",
    "PERL5OPT", "PERL5LIB", "PERLLIB", "PERL5DB", "PERL5SHELL", "RUBYOPT", "RUBYLIB",
    "GEM_HOME", "GEM_PATH", "LUA_INIT", "LUA_PATH", "LUA_CPATH", "PHPRC", "PHP_INI_SCAN_DIR",
    "JAVA_TOOL_OPTIONS", "_JAVA_OPTIONS", "JDK_JAVA_OPTIONS", "JAVA_OPTS", "CLASSPATH",
    "MAVEN_OPTS", "GRADLE_OPTS", "GOFLAGS", "GOPROXY", "GONOSUMDB", "GONOSUMCHECK",
    "GOPRIVATE", "GOTOOLCHAIN", "GOROOT", "GOPATH", "RUSTC_WRAPPER", "RUSTFLAGS",
    "CC", "CXX", "CFLAGS", "CXXFLAGS", "LDFLAGS", "CPPFLAGS", "MAKEFLAGS", "MAKE",
    # git
    "GIT_SSH", "GIT_SSH_COMMAND", "GIT_ASKPASS", "GIT_EXEC_PATH", "GIT_PROXY_COMMAND",
    "GIT_EXTERNAL_DIFF", "GIT_PAGER", "GIT_EDITOR", "GIT_SEQUENCE_EDITOR",
    "GIT_TEMPLATE_DIR", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_TRACE", "GIT_TERMINAL_PROMPT",
    # TLS, ssh, gpg, network clients
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "CURL_HOME",
    "OPENSSL_CONF", "OPENSSL_MODULES", "OPENSSL_ENGINES", "SSLKEYLOGFILE", "WGETRC", "NETRC",
    "SSH_ASKPASS", "SSH_AUTH_SOCK", "SUDO_ASKPASS", "GNUPGHOME",
    # infrastructure tools and cloud SDK files/endpoints (TF_VAR_*, AWS_REGION stay allowed)
    "TF_CLI_CONFIG_FILE", "TF_PLUGIN_CACHE_DIR", "TF_DATA_DIR", "TF_WORKSPACE",
    "KUBECONFIG", "KUBERNETES_SERVICE_HOST", "KUBERNETES_SERVICE_PORT",
    "DOCKER_HOST", "DOCKER_CONFIG", "DOCKER_CERT_PATH", "DOCKER_TLS_VERIFY",
    "AWS_CA_BUNDLE", "AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE",
    "AWS_WEB_IDENTITY_TOKEN_FILE", "AWS_PROFILE", "AZURE_CONFIG_DIR",
    "GOOGLE_APPLICATION_CREDENTIALS",
})
# Prefixes whose whole family is configuration a tool reads.
_INPUT_ENV_DENY_PREFIXES = (
    "BASH_", "LD_", "DYLD_", "MALLOC_", "XDG_", "TERMINFO", "GPG_", "PIP_", "UV_",
    "NPM_CONFIG_", "YARN_", "PNPM_", "COREPACK_", "BUN_", "DENO_", "POETRY_", "PIPENV_", "PDM_",
    "CONDA_", "PYENV_", "BUNDLE_", "RUBY_", "PERL_", "DOTNET_", "CARGO_", "GIT_CONFIG",
    "GIT_SSL_", "TF_CLI_ARGS", "ANSIBLE_", "HELM_", "PULUMI_", "CLOUDSDK_", "AWS_ENDPOINT_URL",
    "AWS_CONTAINER_CREDENTIALS_", "LC_", "BENTO_", "BENTRA_", "OPENBAO_", "BAO_", "VAULT_ADDR",
    "VAULT_TOKEN", "VAULT_CA",
)


def input_env_name(key) -> str | None:
    """The env var name a form answer or runtime variable is exported under, or None when
    it must not become one."""
    name = str(key).upper()
    if not _INPUT_ENV_NAME.fullmatch(name):
        return None
    if name in _INPUT_ENV_DENYLIST or name.endswith("_PROXY"):
        return None
    if name.startswith(_INPUT_ENV_DENY_PREFIXES):
        return None
    return name


# Run variables are set by the people who manage a workflow or a variable collection, and
# operators rely on tool settings among them (PIP_INDEX_URL, HTTPS_PROXY, AWS_PROFILE), so
# the input list above would be far too strict. These names alone are refused: bash or the
# dynamic loader runs code because of them before a step's own first command, which would
# let whoever edits a shared collection run code in every workflow that uses it.
_VARIABLE_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_VARIABLE_ENV_DENYLIST = frozenset({
    "BASH_ENV", "ENV", "SHELLOPTS", "BASHOPTS", "PS4", "PROMPT_COMMAND",
    "LD_PRELOAD", "LD_AUDIT", "BENTRA_RUNNER_TOKEN",
})
_VARIABLE_ENV_DENY_PREFIXES = ("BASH_FUNC_", "BENTRA_PREFETCHED_JOB")


def variable_env_name(key) -> str | None:
    """The env var name a run variable is exported under, or None when it must not
    become one."""
    name = str(key)
    if not _VARIABLE_ENV_NAME.fullmatch(name):
        return None
    upper = name.upper()
    if upper in _VARIABLE_ENV_DENYLIST or upper.startswith(_VARIABLE_ENV_DENY_PREFIXES):
        return None
    return name
