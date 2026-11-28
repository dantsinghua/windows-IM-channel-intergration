procedure CheckResumeAction();
var
  Action: String;
  Reason: String;
  RetryOk: Boolean;
begin
  Action := JsonStr(LastStepJson, 'resume_action');
  Reason := JsonStr(LastStepJson, 'resume_reason');
  if (Action = 'WAIT_USER') and (Reason = 'KERNEL_RETRY_REQUIRES_INTENT') and (not IsSilentRun()) then
  begin
    if MsgBox('Prepare a new kernel switch attempt? The shutdown confirmation is required again.', mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES then
    begin
      OptResumeIntent := 'retry-kernel';
      if OptStageRoot = '' then RetryOk := RunStep('bootstrap')
      else RetryOk := RunStep('clean-reinstall');
      OptResumeIntent := 'resume';
      if not RetryOk then FailWith(LastStepExit, JsonStr(LastStepJson, 'message'));
      Action := JsonStr(LastStepJson, 'resume_action');
    end;
  end;
  if (Action = 'WAIT_USER') and (Reason = 'ROLLBACK_RETRY_REQUIRES_INTENT') and (not IsSilentRun()) then
  begin
    if MsgBox('Resume the unfinished kernel rollback?', mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES then
    begin
      RunStep('rollback-kernel');
      FailWith(LastStepExit, JsonStr(LastStepJson, 'message'));
    end;
  end;
  if Action = 'COMPLETE' then ExitProcess(OK);
  if Action = 'WAIT_REBOOT' then ExitProcess(E_INSTALL_REBOOT_REQUIRED);
  if (Action = 'WAIT_USER') or (Action = 'REJECT') then
    FailWith(E_INSTALL_WAIT_USER, JsonStr(LastStepJson, 'resume_reason'));
  if Action = 'ROLLBACK' then
  begin
    RunStep('rollback-kernel');
    FailWith(LastStepExit, JsonStr(LastStepJson, 'message'));
  end;
  if (Action <> 'RUN_STEP') and (Action <> 'VERIFY_TARGET') then
    FailWith(E_INSTALL_INTERNAL, 'Unknown resume action.');
end;

procedure RunResumePrecheck(var StepName: String; const Action: String);
var
  SavedStageRoot: String;
  Passed: Boolean;
begin
  if StepName <> ST_PRECHECK then Exit;
  if Action <> 'RUN_STEP' then FailWith(E_INSTALL_INTERNAL, 'Invalid precheck action.');
  // Both consumers resolve the live state here; staged preflight is separate.
  SavedStageRoot := OptStageRoot;
  OptStageRoot := '';
  Passed := RunStep(ST_PRECHECK);
  OptStageRoot := SavedStageRoot;
  if not Passed then FailWith(LastStepExit, JsonStr(LastStepJson, 'message'));
  StepName := ST_PAYLOAD_STAGED;
end;
