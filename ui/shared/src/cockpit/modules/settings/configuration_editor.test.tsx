/**
 * DESKTOP-CONFIG-001: the Settings configuration editor. Decision: what the person picks reaches the host's configuration save as exactly that edit, bound to the digest
 * of the document shown; Kriya's answer (saved, qualification still needed) is what the page says; a host without the operation shows no editor.
 */
import { fireEvent, screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { renderWorkspaceShell } from '../../testing/harness';
import { explainReason } from '../../core';

const openSettings = async () => {
  await screen.findByRole('navigation', { name: 'Destinations' });
  fireEvent.click(within(screen.getByRole('navigation', { name: 'Destinations' })).getByRole('button', { name: 'Settings' }));
};

describe('Settings: configuration editor', () => {
  it('a model switch and a disabled Skill are saved as exactly those edits, bound to the digest shown; Kriya\'s answer is reported', async () => {
    const { host } = renderWorkspaceShell({ fixture: { workspace: '/fixture/workspace', configEditor: true } });
    await openSettings();
    const editor = await screen.findByTestId('configuration-editor');
    const select = await within(editor).findByRole('combobox', { name: 'llm model' });
    await waitFor(() => expect(within(select).getByRole('option', { name: 'qwen4:latest' })).toBeInTheDocument()); // the installed models (models.list)
    expect(within(editor).getByText('/fixture/workspace/kriya.yaml')).toBeInTheDocument();
    expect(within(editor).getAllByTitle('MISSING').length).toBeGreaterThan(0); // Kriya's qualification status (in plain words), never the page's
    const bar = within(editor).getByRole('region', { name: 'Save configuration bar' }); // always rendered, even before any edit
    expect(within(bar).getByRole('button', { name: 'Save configuration' })).toBeDisabled();
    fireEvent.change(select, { target: { value: 'qwen4:latest' } });
    fireEvent.click(within(editor).getByRole('checkbox', { name: 'Skill spring-boot' }));
    expect(within(bar).getByText('2 unsaved changes')).toBeInTheDocument();
    fireEvent.click(within(bar).getByRole('button', { name: 'Save configuration' }));
    const saved = await screen.findByTestId('configuration-saved');
    expect(host.configUpdates).toEqual([{ workspace: '/fixture/workspace', base_digest: `sha256:${'a'.repeat(64)}`,
      changes_json: JSON.stringify([{ path: 'llm.model', value: 'qwen4:latest' }, { path: 'skills.disabled', value: ['spring-boot'] }]) }]);
    expect(saved).toHaveTextContent('Configuration saved.');
    expect(saved).toHaveTextContent(/Next: qualify the models for these settings/);
    // reloaded from Kriya: the new model is the saved one and Qualify is offered for it
    expect(await screen.findByRole('button', { name: 'Qualify qwen4:latest…' })).toBeEnabled(); // the editor re-renders from Kriya's re-read document
    expect(host.calls.filter((c) => c.operation === 'configuration.document')).toHaveLength(2);
  });

  // Decision: Qualify is never hidden. With unsaved edits it is shown DISABLED (qualifying the old file would qualify settings the person is changing); "Qualify all"
  // asks the host ONCE for every model Kriya reports not qualified, each model once (the primary serves several roles).
  it('Qualify stays visible but disabled while edits are unsaved; Qualify all asks once for every unqualified model', async () => {
    const { host } = renderWorkspaceShell({ fixture: { workspace: '/fixture/workspace', configEditor: true } });
    await openSettings();
    const editor = await screen.findByTestId('configuration-editor');
    const all = await within(editor).findByRole('button', { name: 'Qualify all 2 models' });
    const one = within(editor).getByRole('button', { name: 'Qualify qwen3-coder:30b…' });
    expect(all).toBeEnabled();
    fireEvent.change(within(editor).getByRole('spinbutton', { name: 'llm temperature' }), { target: { value: '0.2' } });
    expect(within(editor).getByRole('button', { name: 'Qualify all 2 models' })).toBeDisabled();
    expect(within(editor).getByRole('button', { name: 'Qualify qwen3-coder:30b…' })).toBeDisabled();
    expect(within(within(editor).getByRole('region', { name: 'Models to qualify' })).getByText('Save your changes first')).toBeInTheDocument();
    fireEvent.click(within(editor).getByRole('button', { name: 'Discard changes' }));
    expect(one).toBeEnabled();
    fireEvent.click(within(editor).getByRole('button', { name: 'Qualify all 2 models' }));
    await waitFor(() => expect(host.qualificationRequests).toEqual([{ workspace: '/fixture/workspace', models: ['qwen3-coder:30b', 'qwen3.6:35b'] }]));
    expect(await within(editor).findByText('Nothing was started.')).toBeInTheDocument(); // the fixture answers as a cancelled confirmation
  });

  // Decision (C-09 in the editor's words): one model chosen for two cards is said on the card and Save is held - never a raw validation error after Save.
  it('the same model as Primary and Fallback is named on the card and Save stays disabled until a different model is chosen', async () => {
    const { host } = renderWorkspaceShell({ fixture: { workspace: '/fixture/workspace', configEditor: true } });
    await openSettings();
    const editor = await screen.findByTestId('configuration-editor');
    const bar = within(editor).getByRole('region', { name: 'Save configuration bar' });
    const primary = await within(editor).findByRole('combobox', { name: 'llm model' });
    const fallback = within(editor).getByRole('combobox', { name: 'llm_chain[0] model' });
    await waitFor(() => expect(within(primary).getByRole('option', { name: 'qwen4:latest' })).toBeInTheDocument());
    fireEvent.change(primary, { target: { value: 'qwen4:latest' } });
    fireEvent.change(fallback, { target: { value: 'qwen4:latest' } });
    const conflict = within(editor).getByTestId('same-model-conflict');
    expect(conflict).toHaveTextContent('Fallback model is the same model as Primary model.');
    expect(within(editor).getAllByTestId('same-model-conflict')).toHaveLength(1);
    expect(within(bar).getByRole('button', { name: 'Save configuration' })).toBeDisabled();
    fireEvent.change(fallback, { target: { value: 'qwen3-coder:30b' } });
    expect(within(editor).queryByTestId('same-model-conflict')).toBeNull();
    fireEvent.click(within(bar).getByRole('button', { name: 'Save configuration' }));
    await screen.findByTestId('configuration-saved');
    expect(host.configUpdates).toHaveLength(1);
    expect(JSON.parse(host.configUpdates[0]!.changes_json!)).toEqual([{ path: 'llm.model', value: 'qwen4:latest' }, { path: 'llm_chain[0].model', value: 'qwen3-coder:30b' }]);
  });

  // Decision: the run's own bounds are edited here (minutes shown, seconds saved), not only in YAML.
  it('the time budget (minutes) and self-correction turns are shown from Kriya and saved as the exact autonomy fields', async () => {
    const { host } = renderWorkspaceShell({ fixture: { workspace: '/fixture/workspace', configEditor: true } });
    await openSettings();
    const editor = await screen.findByTestId('configuration-editor');
    const budget = await within(editor).findByRole('spinbutton', { name: 'Time budget minutes' });
    const turns = within(editor).getByRole('spinbutton', { name: 'Self-correction turns' });
    expect(budget).toHaveValue(40);
    expect(turns).toHaveValue(4);
    fireEvent.change(budget, { target: { value: '60' } });
    fireEvent.change(turns, { target: { value: '8' } });
    fireEvent.click(within(within(editor).getByRole('region', { name: 'Save configuration bar' })).getByRole('button', { name: 'Save configuration' }));
    await screen.findByTestId('configuration-saved');
    expect(JSON.parse(host.configUpdates[0]!.changes_json!)).toEqual([{ path: 'autonomy.generation_time_budget_seconds', value: 3600 }, { path: 'autonomy.self_correction_loop_max_turns', value: 8 }]);
    expect(await within(editor).findByRole('spinbutton', { name: 'Time budget minutes' })).toHaveValue(60);
  });

  it('a host that does not offer configuration.document shows no editor', async () => {
    renderWorkspaceShell({ fixture: { workspace: '/fixture/workspace' } });
    await openSettings();
    await screen.findByRole('region', { name: 'Recent workspaces' });
    expect(screen.queryByTestId('configuration-editor')).toBeNull();
  });
});

// Decision: on the Project page Kriya's MODELS_NOT_QUALIFIED refusal becomes an action - each model named once, ONE Qualify for all of them - instead of eight role
// lines that point at a terminal; Kriya's full message stays under Details. A host without the Qualify port keeps the generic blocker.
describe('Project page: models not qualified', () => {
  const MESSAGE = 'developer: qwen3-coder:30b (normal identity) is MISSING; planner: qwen3-coder:30b (normal identity) is MISSING. Qualify each with `kriya model qualify --model <model>`';
  const fixture = (configEditor: boolean) => ({ workspace: '/fixture/workspace', configEditor,
    execution: { outcome: 'success' as const, facts: { blockers: [{ code: 'MODELS_NOT_QUALIFIED', message: MESSAGE }] }, configuration: { fields: ['llm_chain'] } } });
  it('offers one Qualify for every unqualified model, right on the Project page', async () => {
    const { host } = renderWorkspaceShell({ fixture: fixture(true) });
    const card = await screen.findByRole('region', { name: 'Model qualification' });
    const list = await within(card).findByRole('list', { name: 'Models to qualify' });
    expect(within(list).getAllByRole('listitem').map((li) => li.textContent)).toEqual(['qwen3-coder:30b Not qualified yet', 'qwen3.6:35b Not qualified yet']);
    fireEvent.click(within(card).getByRole('button', { name: 'Qualify 2 models' }));
    await waitFor(() => expect(host.qualificationRequests).toEqual([{ workspace: '/fixture/workspace', models: ['qwen3-coder:30b', 'qwen3.6:35b'] }]));
    // Kriya's raw refusal appears exactly once - inside the card's collapsed Details - never again in the generic blocker list
    expect(screen.getAllByText(/kriya model qualify/)).toHaveLength(1);
    expect(within(card).getByText(/kriya model qualify/)).not.toBeVisible();
  });
  it('a model that failed qualification says why in plain words, and the way forward is choosing another model', async () => {
    const failed = { ...fixture(true), configEditor: 'primary-failed' as const };
    const { host } = renderWorkspaceShell({ fixture: failed });
    const card = await screen.findByRole('region', { name: 'Model qualification' });
    expect(await within(card).findByText('qwen3-coder:30b did not pass qualification')).toBeInTheDocument();
    const list = within(card).getByRole('list', { name: 'Models to qualify' });
    expect(within(list).getAllByRole('listitem').filter((li) => li.parentElement === list)).toHaveLength(1); // the qualified fallback is not listed
    const why = within(list).getByRole('note', { name: 'Why it is not qualified' });
    expect(within(why).getByText(/answered a prompt larger than the context window instead of refusing it/)).toBeInTheDocument();
    expect(within(why).getByText('(over_context_refusal: FAIL)')).toBeInTheDocument(); // Kriya's own reason stays visible
    expect(within(why).getByText(/expected to fail the same way/)).toBeInTheDocument(); // a server check: re-qualifying will not help
    expect(within(card).getByRole('button', { name: 'Qualify again' })).not.toHaveClass('ck-primary');
    fireEvent.click(within(card).getByRole('button', { name: 'Choose another model in Settings' }));
    const editor = await screen.findByTestId('configuration-editor');
    const primary = await within(editor).findByRole('group', { name: 'Primary model' });
    const settingsWhy = await within(primary).findByRole('note', { name: 'Why it is not qualified' });
    expect(within(settingsWhy).getByText(/instead of refusing it/)).toBeInTheDocument();
    fireEvent.click(within(settingsWhy).getByRole('button', { name: 'Choose another model' }));
    expect(within(primary).getByRole('combobox', { name: 'llm model' })).toHaveFocus();
    expect(within(primary).getByRole('button', { name: 'Qualify qwen3-coder:30b again…' })).toBeInTheDocument();
    expect(within(editor).getByRole('group', { name: 'Fallback model' }).querySelector('.ck-why')).toBeNull(); // nothing to explain for a qualified model
    expect(host.qualificationRequests).toEqual([]); // explaining starts nothing
  });
  it('explains each kind of reason Kriya sends, and never guesses at one it does not know', () => {
    expect(explainReason('over_context_refusal: FAIL')).toMatchObject({ server: true, code: 'over_context_refusal: FAIL' });
    expect(explainReason('structured_redirect: FAIL')).toMatchObject({ server: false, text: expect.stringMatching(/another file/) });
    expect(explainReason('context_capacity: UNAVAILABLE').text).toMatch(/could not run/);
    expect(explainReason('context_capacity: not run').text).toMatch(/has not been run/);
    expect(explainReason('brand_new_check: FAIL')).toEqual({ text: 'brand_new_check: FAIL', code: 'brand_new_check: FAIL', server: false });
    expect(explainReason('no qualification record for this exact runtime and inference settings').text).toBe('no qualification record for this exact runtime and inference settings');
  });
  it('a host without Qualify keeps Kriya\'s message as the blocker', async () => {
    renderWorkspaceShell({ fixture: fixture(false) });
    expect(await screen.findByText(/Qualify each with/)).toBeInTheDocument();
    expect(screen.queryByRole('region', { name: 'Model qualification' })).toBeNull();
  });
});
