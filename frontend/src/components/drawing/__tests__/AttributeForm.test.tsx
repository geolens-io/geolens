import { act, fireEvent, render, screen } from '@/test/test-utils';
import userEvent from '@testing-library/user-event';
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest';
import { AttributeForm } from '@/components/drawing/AttributeForm';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

const originalTimezone = process.env.TZ;

beforeAll(() => {
  process.env.TZ = 'America/New_York';
});

afterAll(() => {
  if (originalTimezone === undefined) delete process.env.TZ;
  else process.env.TZ = originalTimezone;
});

afterEach(() => {
  process.env.TZ = 'America/New_York';
});

function deferred() {
  let resolve!: () => void;
  const promise = new Promise<void>((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

describe('AttributeForm submission', () => {
  const columns = [
    { name: 'site', type: 'text' },
    { name: 'crew', type: 'text' },
    { name: 'verified', type: 'boolean' },
    { name: 'serial', type: 'bigint' },
  ];

  function formProps() {
    return { open: true, columns, onSubmit: vi.fn(), onOpenChange: vi.fn(), onCancel: vi.fn() };
  }

  it('patches only the changed field even after the form rerenders', () => {
    const props = formProps();
    const initialValues = { site: 'North', crew: 'A', verified: null, serial: '9007199254740993' };
    const { rerender } = render(<AttributeForm {...props} initialValues={initialValues} />);
    fireEvent.change(screen.getByLabelText('site'), { target: { value: 'South' } });
    rerender(<AttributeForm {...props} columns={[...columns]} initialValues={{ ...initialValues }} />);
    expect(screen.getByLabelText('site')).toHaveValue('South');
    expect(screen.getByRole('checkbox')).toBePartiallyChecked();
    fireEvent.click(screen.getByRole('button', { name: 'common:save' }));
    expect(props.onSubmit).toHaveBeenCalledWith({ site: 'South' });
  });

  it('does not patch a reverted edit or an untouched empty string', () => {
    const props = formProps();
    render(<AttributeForm {...props} initialValues={{ site: 'North', crew: '' }} />);
    fireEvent.change(screen.getByLabelText('site'), { target: { value: 'South' } });
    fireEvent.change(screen.getByLabelText('site'), { target: { value: 'North' } });
    fireEvent.click(screen.getByRole('button', { name: 'common:save' }));
    expect(props.onSubmit).not.toHaveBeenCalled();
    expect(props.onOpenChange).toHaveBeenCalledWith(false);
  });

  it('sends a value restored after a save whose outcome is unknown', async () => {
    const onSubmit = vi.fn();
    render(
      <AttributeForm
        open
        onOpenChange={vi.fn()}
        columns={columns}
        onSubmit={onSubmit}
        onCancel={vi.fn()}
        initialValues={{ site: 'North', crew: 'A' }}
      />,
    );
    const save = screen.getByRole('button', { name: 'common:save' });
    fireEvent.change(screen.getByLabelText('site'), { target: { value: 'South' } });
    await act(async () => fireEvent.click(save));
    fireEvent.change(screen.getByLabelText('site'), { target: { value: 'North' } });
    await act(async () => fireEvent.click(save));

    expect(onSubmit.mock.calls).toEqual([[{ site: 'South' }], [{ site: 'North' }]]);
  });

  it('distinguishes clearing a value and explicitly unchecking a nullable boolean', () => {
    const props = formProps();
    render(<AttributeForm {...props} initialValues={{ site: 'North', verified: null }} />);
    fireEvent.change(screen.getByLabelText('site'), { target: { value: '' } });
    fireEvent.click(screen.getByRole('checkbox'));
    fireEvent.click(screen.getByRole('checkbox'));
    fireEvent.click(screen.getByRole('button', { name: 'common:save' }));
    expect(props.onSubmit).toHaveBeenCalledWith({ site: null, verified: false });
  });

  it('keeps the draft until an unsafe integer has been corrected', () => {
    const props = formProps();
    render(<AttributeForm {...props} initialValues={{ serial: 7 }} />);
    fireEvent.change(screen.getByLabelText('site'), { target: { value: 'North' } });
    const serial = screen.getByLabelText('serial');
    fireEvent.change(serial, { target: { value: '9007199254740993' } });
    fireEvent.click(screen.getByRole('button', { name: 'common:save' }));
    expect(props.onSubmit).not.toHaveBeenCalled();
    expect(serial).toBeInvalid();
    expect(serial).toHaveFocus();
    expect(serial).toHaveAccessibleDescription('dataset:attributes.editInvalidValue');
    fireEvent.change(serial, { target: { value: '23' } });
    fireEvent.click(screen.getByRole('button', { name: 'common:save' }));
    expect(props.onSubmit).toHaveBeenCalledWith({ site: 'North', serial: 23 });
  });

  it('drops validation errors when another sketch replaces an open draft', () => {
    const props = formProps();
    const { rerender } = render(<AttributeForm {...props} session="first" />);
    fireEvent.change(screen.getByLabelText('serial'), { target: { value: '9007199254740993' } });
    fireEvent.click(screen.getByRole('button', { name: 'common:save' }));
    expect(screen.getByLabelText('serial')).toBeInvalid();
    rerender(<AttributeForm {...props} session="second" />);
    expect(screen.getByLabelText('serial')).toBeValid();
    fireEvent.click(screen.getByRole('button', { name: 'common:save' }));
    expect(props.onSubmit).toHaveBeenCalledWith({});
  });

  it('starts each sketch empty and still lets Skip omit all attributes', async () => {
    const props = formProps();
    const { rerender } = render(<AttributeForm {...props} />);
    fireEvent.change(screen.getByLabelText('site'), { target: { value: 'North' } });
    await userEvent.click(screen.getByRole('button', { name: 'common:save' }));
    expect(props.onSubmit).toHaveBeenCalledWith({ site: 'North' });
    rerender(<AttributeForm {...props} open={false} />);
    rerender(<AttributeForm {...props} />);
    expect(screen.getByLabelText('site')).toHaveValue('');
    fireEvent.change(screen.getByLabelText('site'), { target: { value: 'South' } });
    fireEvent.click(screen.getByRole('button', { name: 'attributeForm.skip' }));
    expect(props.onSubmit).toHaveBeenLastCalledWith({});
  });

  it.each([
    ['America/New_York', '0001-01-01T00:00:00Z'],
    ['Asia/Tokyo', '9999-12-31T23:59:59Z'],
  ])('preserves an instant outside the supported local year range in %s', (timezone, original) => {
    process.env.TZ = timezone;
    const onSubmit = vi.fn();
    render(
      <AttributeForm
        open
        onOpenChange={vi.fn()}
        columns={[
          { name: 'site', type: 'text' },
          { name: 'observed_at', type: 'timestamp with time zone' },
        ]}
        initialValues={{ observed_at: original }}
        onSubmit={onSubmit}
        onCancel={vi.fn()}
      />,
    );

    const input = screen.getByLabelText('observed_at');
    expect(input).toHaveAttribute('type', 'text');
    expect(input).toHaveValue(original);
    fireEvent.change(screen.getByLabelText('site'), { target: { value: 'North' } });
    fireEvent.click(screen.getByRole('button', { name: 'common:save' }));
    expect(onSubmit).toHaveBeenCalledWith({ site: 'North' });
  });

  it('hydrates and preserves an unchanged timezone-aware instant', () => {
    const onSubmit = vi.fn();
    render(
      <AttributeForm
        open
        onOpenChange={vi.fn()}
        columns={[
          { name: 'site', type: 'text' },
          { name: 'observed_at', type: 'timestamp with time zone' },
        ]}
        initialValues={{ observed_at: '2026-11-01T06:30:00Z' }}
        onSubmit={onSubmit}
        onCancel={vi.fn()}
      />,
    );

    expect(screen.getByLabelText('observed_at')).toHaveValue('2026-11-01T01:30');
    fireEvent.change(screen.getByLabelText('site'), { target: { value: 'North' } });
    fireEvent.click(screen.getByRole('button', { name: 'common:save' }));
    expect(onSubmit).toHaveBeenCalledWith({ site: 'North' });
  });

  it('hydrates API precision into valid DOM values and preserves full unchanged values', () => {
    const onSubmit = vi.fn();
    render(
      <AttributeForm
        open
        onOpenChange={vi.fn()}
        columns={[
          { name: 'site', type: 'text' },
          { name: 'aware_at', type: 'timestamp with time zone' },
          { name: 'local_at', type: 'timestamp without time zone' },
        ]}
        initialValues={{
          aware_at: '2026-07-11T14:30:00.123456Z',
          local_at: '2026-07-11T10:30:00.123456',
        }}
        onSubmit={onSubmit}
        onCancel={vi.fn()}
      />,
    );

    expect(screen.getByLabelText('aware_at')).toHaveValue('2026-07-11T10:30:00.123');
    expect(screen.getByLabelText('local_at')).toHaveValue('2026-07-11T10:30:00.123');
    fireEvent.change(screen.getByLabelText('site'), { target: { value: 'North' } });
    fireEvent.click(screen.getByRole('button', { name: 'common:save' }));
    expect(onSubmit).toHaveBeenCalledWith({ site: 'North' });
  });

  it('converts a new local timestamp to an explicit instant but preserves a naive wall clock', () => {
    const onSubmit = vi.fn();
    render(
      <AttributeForm
        open
        onOpenChange={vi.fn()}
        columns={[
          { name: 'aware_at', type: 'timestamp' },
          { name: 'local_at', type: 'timestamp without time zone' },
        ]}
        onSubmit={onSubmit}
        onCancel={vi.fn()}
      />,
    );

    fireEvent.change(screen.getByLabelText('aware_at'), { target: { value: '2026-07-11T10:30' } });
    fireEvent.change(screen.getByLabelText('local_at'), { target: { value: '2026-07-11T10:30' } });
    fireEvent.click(screen.getByRole('button', { name: 'common:save' }));

    expect(onSubmit).toHaveBeenCalledWith({
      aware_at: '2026-07-11T14:30:00Z',
      local_at: '2026-07-11T10:30',
    });
  });

  it('leaves an invalid DST-gap wall clock unchanged for backend validation', () => {
    const onSubmit = vi.fn();
    render(
      <AttributeForm
        open
        onOpenChange={vi.fn()}
        columns={[{ name: 'aware_at', type: 'timestamp with time zone' }]}
        onSubmit={onSubmit}
        onCancel={vi.fn()}
      />,
    );

    fireEvent.change(screen.getByLabelText('aware_at'), { target: { value: '2026-03-08T02:30' } });
    fireEvent.click(screen.getByRole('button', { name: 'common:save' }));

    expect(onSubmit).toHaveBeenCalledWith({ aware_at: '2026-03-08T02:30' });
    expect(screen.getByLabelText('aware_at')).toHaveValue('2026-03-08T02:30');
  });

  it('keeps the form stable and blocks duplicate edits while a save is pending', async () => {
    const save = deferred();
    const onSubmit = vi.fn(() => save.promise);
    render(
      <AttributeForm
        open
        onOpenChange={vi.fn()}
        columns={[{ name: 'population', type: 'integer' }]}
        onSubmit={onSubmit}
        onCancel={vi.fn()}
      />,
    );

    const input = screen.getByLabelText('population');
    const saveButton = screen.getByRole('button', { name: 'common:save' });
    fireEvent.change(input, { target: { value: '250' } });
    fireEvent.click(saveButton);

    expect(onSubmit).toHaveBeenCalledTimes(1);
    expect(input).toBeDisabled();
    expect(saveButton).toBeDisabled();
    fireEvent.click(saveButton);
    expect(onSubmit).toHaveBeenCalledTimes(1);

    await act(async () => {
      save.resolve();
      await save.promise;
    });

    expect(input).toBeEnabled();
    expect(input).toHaveValue(250);
  });

  it.each(['attributeForm.skip', 'common:cancel', 'close'])('ignores a click on %s left over from the tap that opened it', async (name) => {
    const props = formProps();
    render(<AttributeForm {...props} />);
    const button = screen.getByRole('button', { name });
    const calls = () => [props.onSubmit, props.onCancel, props.onOpenChange].flatMap((fn) => fn.mock.calls);

    fireEvent.click(button, { detail: 1 });
    expect(calls()).toHaveLength(0);

    await userEvent.setup().click(button);
    expect(calls()).toHaveLength(1);
  });

  it.each(['attributeForm.skip', 'common:cancel', 'close'])('takes a click on %s without a press once the window has been open for a while', (name) => {
    const now = vi.spyOn(performance, 'now');
    try {
      now.mockReturnValue(1000);
      const props = formProps();
      render(<AttributeForm {...props} />);
      now.mockReturnValue(1700);
      fireEvent.click(screen.getByRole('button', { name }), { detail: 1 });
      expect([props.onSubmit, props.onCancel, props.onOpenChange].flatMap((fn) => fn.mock.calls)).toHaveLength(1);
    } finally {
      now.mockRestore();
    }
  });

  it('takes a click without a press from the keyboard', () => {
    const props = formProps();
    render(<AttributeForm {...props} />);
    fireEvent.click(screen.getByRole('button', { name: 'common:cancel' }), { detail: 0 });
    expect(props.onCancel).toHaveBeenCalledOnce();
  });

  it('blocks Escape dismissal while a save is pending', async () => {
    const save = deferred();
    const onOpenChange = vi.fn();
    const user = userEvent.setup();
    render(
      <AttributeForm
        open
        onOpenChange={onOpenChange}
        columns={[{ name: 'population', type: 'integer' }]}
        onSubmit={() => save.promise}
        onCancel={vi.fn()}
      />,
    );

    await user.click(screen.getByRole('button', { name: 'common:save' }));
    await user.keyboard('{Escape}');

    expect(onOpenChange).not.toHaveBeenCalled();

    await act(async () => {
      save.resolve();
      await save.promise;
    });
  });
});
