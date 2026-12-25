import { render, screen } from '@/test/test-utils';
import { AlertDialog, AlertDialogContent, AlertDialogFooter, AlertDialogTitle } from '../alert-dialog';

describe('AlertDialogFooter', () => {
  // jsdom lays nothing out, so the classes are what can be checked.
  it('lets a small dialog wrap its buttons instead of fixing two columns', () => {
    render(
      <AlertDialog open>
        <AlertDialogContent size="sm" aria-describedby={undefined}>
          <AlertDialogTitle>t</AlertDialogTitle>
          <AlertDialogFooter data-testid="footer" />
        </AlertDialogContent>
      </AlertDialog>,
    );
    const footer = screen.getByTestId('footer').className;
    expect(footer).toContain('flex-wrap-reverse');
    expect(footer).not.toContain('grid-cols-2');
  });
});
