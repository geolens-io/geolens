import { render, screen } from '@/test/test-utils';
import { WorkflowRail } from '../WorkflowRail';

it('labels its steps without headings that would skip levels under the page title', () => {
  render(<WorkflowRail mode="upload" phase="idle" />);
  expect(screen.getByText('Stage files')).toBeInTheDocument();
  expect(screen.queryByRole('heading')).not.toBeInTheDocument();
});
