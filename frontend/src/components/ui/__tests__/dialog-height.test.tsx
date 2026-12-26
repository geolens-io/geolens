import { render, screen } from '@/test/test-utils';
import { AttributeForm } from '@/components/drawing/AttributeForm';
import { Dialog, DialogContent, DialogTitle } from '../dialog';

const FITS_THE_SCREEN = ['max-h-[calc(100dvh-2rem)]', 'overflow-y-auto'];

function renderDialog(className?: string) {
  render(
    <Dialog open>
      <DialogContent className={className} aria-describedby={undefined}>
        <DialogTitle>Title</DialogTitle>
      </DialogContent>
    </Dialog>,
  );
  return screen.getByRole('dialog');
}

describe('dialog height', () => {
  it('stays within the screen and scrolls when its content is taller', () => {
    expect(renderDialog()).toHaveClass(...FITS_THE_SCREEN);
  });

  it('lets a dialog set its own limits', () => {
    const dialog = renderDialog('max-h-none overflow-hidden');
    expect(dialog).toHaveClass('max-h-none', 'overflow-hidden');
    expect(dialog).not.toHaveClass(FITS_THE_SCREEN[0]);
    expect(dialog).not.toHaveClass(FITS_THE_SCREEN[1]);
  });

  it('keeps the buttons of an attribute form with many columns within reach', () => {
    const columns = Array.from({ length: 31 }, (_, i) => ({ name: `field_${i}`, type: 'text' }));
    render(<AttributeForm open columns={columns} onOpenChange={vi.fn()} onSubmit={vi.fn()} onCancel={vi.fn()} />);
    expect(screen.getByRole('dialog')).toHaveClass(...FITS_THE_SCREEN);
  });
});
