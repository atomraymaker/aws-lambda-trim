# aws-lambda-trim

Many projects deploy one large code bundle to many Lambda functions. Each
function then carries code and dependencies it does not use. A change to one
handler can also make every function appear to need a deployment.

`aws-lambda-trim` creates a separate package for each Lambda handler. It follows
the handler's imports, copies reachable project code, and copies the installed
dependencies it needs from the active Python environment.

Smaller Lambda-specific packages can reduce the code Lambda must load, which
may improve cold starts. The benefit depends on the function and runtime. They
also make deployment changes more precise: zip each handler's output, compare
artifact hashes, and deploy only functions whose handler, reachable code, or
dependencies changed.

The trimmer does not install, download, or clone dependencies. Run it from the
Lambda project with that project's virtual environment active. Continue using
your existing deployment system after the trim step. Install the trimmer into
that environment once:

```sh
python -m pip install -e /path/to/aws-lambda-trim
```

That installs the trimmer itself. Each trim run only copies dependencies that
are already installed in the active environment.

## One config, explicit actions

Create `lambda-trim.toml` in the project:

```toml
[[handlers]]
handler = "src/handlers/users.py"
output = "build/users"

[[handlers]]
handler = "src/handlers/orders.py"
output = "build/orders"
```

Choose the actions you want:

```sh
# PR: test temporary trimmed copies; write no deploy output
lambda-trim lambda-trim.toml --test

# Deploy: write clean per-handler folders and deterministic zip files
lambda-trim lambda-trim.toml --output --zip

# Do both: test first, then write clean output folders and zip files
lambda-trim lambda-trim.toml --output --test --zip
```

`--output` and `--test` can be used separately or together. `--zip` requires
`--output`. The default `--jobs auto` runs handlers in parallel and shares the
import analysis. It parses only files reachable from configured handlers, and
shares parsed imports and module lookups when handlers overlap. Use `--jobs 1`
to run one handler at a time.

Output folders in the config are generated artifacts. `--output` replaces the
configured output folder. With `--zip`, it also writes a sibling `.zip` file,
for example `build/users.zip`. Zip entries are sorted and have normalized
timestamps and permissions, so unchanged package contents produce stable zip
bytes with the same Python/zlib compression runtime.

## Testing trimmed copies

`--test` builds a temporary runtime package for each handler, copies that
package to a separate test workspace, copies in tests that import the handler's
reachable modules, and runs the tests against the copied code. It then discards
the temporary workspaces. It does not create or modify deploy output.

By default it uses Python's `unittest` discovery. It also copies local test
helpers, relevant `conftest.py` files, and `tests/fixtures/`. For a pytest
project, set the test command in the config:

```toml
# Put this top-level key before the first [[handlers]] entry.
test_command = ["{python}", "-m", "pytest", "-q", "tests"]
```

`{python}` is replaced with the active environment's Python executable. The
test workspace contains the trimmed package, selected tests, and their test
support files. Test-only dependencies must already be installed in the active
environment.

## Manual includes

Static analysis cannot find every runtime-loaded module or data file. Add
explicit includes for those cases:

```toml
[[handlers]]
handler = "src/handlers/reports.py"
output = "build/reports"
include_modules = ["app.reports.csv_plugins"]
include_files = ["assets/report-templates/**", "config/report_defaults.json"]
trim_boto_data = true
# Include services selected dynamically or outside reachable source.
include_boto_services = ["s3", "dynamodb"]
```

Module includes can name local modules or installed dependencies. File includes
are project-relative paths or glob patterns. A missing module or file match
fails the build.

`trim_boto_data` is opt-in. It detects common boto3 and botocore client/resource
factories in reachable Python files, including imported aliases, `Session`
objects, literal `import_module()` calls, and `typing.cast()` wrappers. It
resolves literal service names and simple constant strings, plus services in
`include_boto_services`. If a factory or service cannot be resolved safely, the
build fails rather than dropping a possibly used service. The option removes
unused service-model directories from `botocore/data` and `boto3/data`. It keeps
shared endpoint and retry data.

## Development

The project flake provides the development and test environment:

```sh
nix develop
python -m pip install -e .
python -m unittest discover -s tests -v
```

## Scope

The trimmer follows regular and relative Python imports, plus literal
`importlib.import_module("...")` and `__import__("...")` calls. It copies whole
third-party distributions and their required distribution dependencies from
the active environment.

With `trim_boto_data`, only detected and explicitly included boto service
models are retained.

Computed runtime imports cannot be inferred. Use `include_modules` for those.
Arbitrary runtime imports, computed service names, and custom wrappers cannot
always be inferred. If the scanner reports uncertain boto usage, keep trimming
disabled or make the service usage statically identifiable.
Build and test in an environment that matches the Lambda runtime and
architecture. Zip bytes may differ across Python/zlib versions, so use the same
toolchain in CI and deployment builds.
