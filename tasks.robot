*** Settings ***
Documentation     Robot Framework verification suite for Hybrid Multi-Portal Menu RPA Orchestrator.
Library           Process
Library           OperatingSystem
Library           Collections
Library           String

*** Variables ***
${PYTHON}         python
${PROJECT_ROOT}   ${CURDIR}
${SAMPLE_CMD}     Mark Butter Naan out of stock
${INVALID_CMD}    Change Butter Naan price to 0

*** Test Cases ***
Verify Offline Parser Rejects Invalid Price Zero
    [Documentation]    Ensures Pydantic validation rejects price=0 with exit code 2 and VALIDATION_ERROR.
    ${result}=    Run Process    ${PYTHON}    ${PROJECT_ROOT}${/}trigger_bot.py    ${INVALID_CMD}    --json    cwd=${PROJECT_ROOT}
    Log    STDOUT: ${result.stdout}
    Log    STDERR: ${result.stderr}
    Should Be Equal As Integers    ${result.rc}    2
    ${payload}=    Evaluate    json.loads($result.stdout)    modules=json
    Should Be Equal As Strings    ${payload}[status]    VALIDATION_ERROR
    Length Should Be    ${payload}[jobs]    0

Verify End To End Orchestrator Command Execution
    [Documentation]    Runs a live multi-platform menu command via trigger_bot.py and asserts clean completion.
    ${result}=    Run Process    ${PYTHON}    ${PROJECT_ROOT}${/}trigger_bot.py    ${SAMPLE_CMD}    --json    --export-csv    cwd=${PROJECT_ROOT}
    Log    STDOUT: ${result.stdout}
    Log    STDERR: ${result.stderr}
    Should Be Equal As Integers    ${result.rc}    0
    ${payload}=    Evaluate    json.loads($result.stdout)    modules=json
    ${status}=    Get From Dictionary    ${payload}    status
    Should Be True    '${status}' in ['SUCCESS', 'DUPLICATE']
    ${csv_path}=    Get From Dictionary    ${payload}    csv_path
    Should Not Be Empty    ${csv_path}
    File Should Exist    ${csv_path}
    Log    Robot Verification Passed | Status=${status} | CSV=${csv_path} | DurationMs=${payload}[duration_ms]
