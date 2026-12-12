/**
 * TOKENIZER-OVERHEAD-001 (owner GO 0.0.34): a run whose first model request Kriya refused before dispatch (live 20261212T111451-e3d1573a) said only
 * "Kriya could not complete the requested change", with the reason folded away. The card now says what happened in plain words (from the recorded
 * failure category), shows the two recorded numbers, and offers Settings, where the fix is; a different failure keeps its own sentence and no button.
 */
import { act, fireEvent, screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { conciseBudgetWhy } from '../modules/workspace/CurrentRun';
import { renderWorkspaceShell } from '../testing/harness';

const LIVE_ERROR = 'CONTEXT_BUDGET_UNSATISFIABLE: the request needs about 65542 prompt tokens (qualified_byte_bound) plus at least 1024 output tokens and a 256-token dispatch safety margin (66822 tokens in all), but the served context window is 65536 (requested_per_request). Nothing was sent to the model.';

async function failed(budgetRefusal?: { category: 'context_budget_unsatisfiable' | 'output_budget_unsatisfiable'; error: string }) {
  const mounted = renderWorkspaceShell({ fixture: { workspace: '/fixture/workspace', execution: { outcome: 'failure', ...(budgetRefusal ? { budgetRefusal } : {}) } } });
  await screen.findByRole('navigation', { name: 'Destinations' });
  fireEvent.change(await screen.findByRole('textbox', { name: 'Engineering goal' }), { target: { value: 'Create hello.py that prints hello world' } });
  await screen.findAllByText(/^✓ Ready/);
  fireEvent.click(screen.getByRole('button', { name: /^Start Run$/ }));
  const bar = await screen.findByRole('region', { name: 'Current run' });
  for (let i = 0; i < 4; i += 1) act(() => mounted.host.exec!.advance());
  await waitFor(() => expect(bar).toHaveAttribute('data-outcome', 'failure'));
  return bar;
}

describe('a request refused before dispatch', () => {
  it('says so in plain words with the recorded numbers and offers Settings', async () => {
    const bar = await failed({ category: 'context_budget_unsatisfiable', error: LIVE_ERROR });
    expect(within(bar).getByTestId('failure-summary')).toHaveTextContent("would not fit the model's context window. Nothing was sent and nothing was changed.");
    const fix = within(bar).getByTestId('settings-fix');
    expect(fix).toHaveTextContent("Estimated prompt: about 65,542 tokens; the model's window: 65,536 tokens.");
    fireEvent.click(within(fix).getByRole('button', { name: 'Open Settings' }));
    expect(await screen.findByRole('region', { name: 'Recent workspaces' })).toBeInTheDocument(); // the Settings page
  });

  it('a different failure keeps its own sentence and offers no Settings fix', async () => {
    const bar = await failed();
    expect(within(bar).queryByTestId('settings-fix')).toBeNull();
    expect(within(bar).getByTestId('failure-summary')).not.toHaveTextContent('context window');
  });

  it('reads both recorded message shapes and nothing else', () => {
    expect(conciseBudgetWhy(LIVE_ERROR)).toBe("Estimated prompt: about 65,542 tokens; the model's window: 65,536 tokens.");
    expect(conciseBudgetWhy('CONTEXT_BUDGET_UNSATISFIABLE: the request needs about 70000 prompt tokens ... but the largest allowed context window is 65536 (qualified; preferred 32768).')).toBe("Estimated prompt: about 70,000 tokens; the model's window: 65,536 tokens.");
    expect(conciseBudgetWhy('something else')).toBeNull();
  });
});
