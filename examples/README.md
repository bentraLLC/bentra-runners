# Examples

Sample Bentra workflows you can point a workflow at (repository source, working directory set
to the example's folder).

| Example | What it does |
|---|---|
| [`github-smoke-test/`](github-smoke-test/) | Creates a throwaway GitHub repository, writes a file, verifies it and deletes the repository, to prove a runner's network path and a GitHub token end to end. Attach a variable collection with a secret `github_token` (a token with `repo` scope). |

More examples, including modules for every runtime, are in
[bentra-module-examples](https://github.com/bentraLLC/bentra-module-examples).
