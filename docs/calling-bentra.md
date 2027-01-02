# Calling Bentra from a step

A script step (`run:`) of a workflow can call Bentra as the workflow's own identity
(`workflow/<slug>`). It may do what a workspace Admin granted that identity, and nothing until
then. Needs a Bentra with the runtime API switched on.

```yaml
steps:
  - name: Look up the stacks
    run: |
      bentra identity                      # who this is and what it may do
      bentra run                           # the run this step is part of
      bentra api GET /stacks/ | jq -r '.results[].name'
      bentra api POST /stacks/$STACK_ID/operations/ --data '{"operation": "plan"}'
```

`bentra` prints the JSON answer and exits with 0; a refusal prints the reason and exits with 1.
`--data` takes JSON, `@file` or `-` for standard input.

Anything else can use the two variables behind it:

| Variable | What it holds |
|---|---|
| `BENTRA_RUNTIME_URL` | The API's address, ending in `/` |
| `BENTRA_CREDENTIAL_FILE` | A file with the credential, for `Authorization: Bearer` |

Read the file at every call. A credential lasts 15 minutes and the runner replaces the file before
then. It is deleted when the step ends, and the credential stops working when the run ends or the
identity is disabled. A process a step leaves running is not stopped with the step, only with the
job, and finds no credential any more. Printed, it is masked in the log.

Without a credential neither variable is set and the step runs as usual. Module steps and Stack
runs never get one: their code isn't the workflow's own.
