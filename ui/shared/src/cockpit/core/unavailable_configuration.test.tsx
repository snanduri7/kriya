/** DESKTOP-ONBOARDING-001: a configuration waiting for approval is never presented as an empty Skills/Tools library or as a broken file. */
import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { UnavailableConfiguration } from './catalogView';

describe('UnavailableConfiguration', () => {
  it('CONFIG_AUTHORITY_REFUSED says the configuration awaits approval and keeps Kriya\'s code and message', () => {
    render(<UnavailableConfiguration reason={{ code: 'CONFIG_AUTHORITY_REFUSED', message: '21 field(s) need an operator approval' }} />);
    const note = screen.getByTestId('awaiting-approval');
    expect(note).toHaveTextContent('waiting for your approval');
    expect(note).toHaveTextContent('an empty list does not mean there is none');
    expect(note).toHaveTextContent('CONFIG_AUTHORITY_REFUSED: 21 field(s) need an operator approval');
  });
  it('any other reason keeps the generic wording', () => {
    render(<UnavailableConfiguration reason={{ code: 'CONFIG_LOAD_FAILED', message: 'bad yaml' }} />);
    expect(screen.queryByTestId('awaiting-approval')).toBeNull();
    expect(screen.getByRole('status')).toHaveTextContent('could not resolve this folder');
  });
});
