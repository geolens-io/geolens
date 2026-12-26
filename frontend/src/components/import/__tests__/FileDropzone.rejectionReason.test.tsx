/** react-dropzone's own FileError.message is English-only; the rejection
 *  toast must show a translated reason instead of that library text. */
import i18n from 'i18next';
import { render, screen, waitFor } from '@/test/test-utils';
import { changeTestLanguage } from '@/test/i18n';
import userEvent from '@testing-library/user-event';
import { toast } from 'sonner';
import { FileDropzone } from '../FileDropzone';

vi.mock('sonner', () => ({ toast: { error: vi.fn() } }));

describe('FileDropzone rejection reason', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  afterEach(async () => {
    await i18n.changeLanguage('en');
  });

  it('translates a too-large rejection instead of react-dropzone\'s English message', async () => {
    await changeTestLanguage('es');
    const user = userEvent.setup({ applyAccept: false });
    render(<FileDropzone onFilesAccepted={() => {}} maxSizeMb={1} />);

    const oversized = new File([new Uint8Array(2 * 1024 * 1024)], 'parcels.gpkg');
    await user.upload(screen.getByLabelText(i18n.t('import:dropzone.ariaLabel')), oversized);

    await waitFor(() => expect(toast.error).toHaveBeenCalled());
    const message = vi.mocked(toast.error).mock.calls[0][0] as string;

    expect(message).toContain(i18n.t('import:dropzone.rejectionReason.fileTooLarge', { size: 1 }));
    expect(message).not.toMatch(/larger than/i);
  });

  it('names the mode that takes a .3tz dropped in the geospatial files mode', async () => {
    const user = userEvent.setup({ applyAccept: false });
    render(<FileDropzone onFilesAccepted={() => {}} allowedExtensions={['.gpkg', '.csv']} enabledKindOnlyExtensions={['.3tz']} />);

    await user.upload(screen.getByLabelText(i18n.t('import:dropzone.ariaLabel')), new File(['x'], 'city.3tz'));

    await waitFor(() => expect(toast.error).toHaveBeenCalled());
    const message = vi.mocked(toast.error).mock.calls[0][0] as string;
    expect(message).toContain('city.3tz');
    expect(message).toContain(i18n.t('import:upload.kindTileset'));
  });

  it('keeps the unsupported-type reason when the instance disables the mode extension', async () => {
    const user = userEvent.setup({ applyAccept: false });
    render(<FileDropzone onFilesAccepted={() => {}} allowedExtensions={['.gpkg', '.csv']} />);

    await user.upload(screen.getByLabelText(i18n.t('import:dropzone.ariaLabel')), new File(['x'], 'city.3tz'));

    await waitFor(() => expect(toast.error).toHaveBeenCalled());
    const message = vi.mocked(toast.error).mock.calls[0][0] as string;
    expect(message).not.toContain(i18n.t('import:upload.kindTileset'));
    expect(message).toContain('.gpkg, .csv');
  });

  it('keeps the size reason next to the mode hint', async () => {
    const user = userEvent.setup({ applyAccept: false });
    render(
      <FileDropzone
        onFilesAccepted={() => {}}
        allowedExtensions={['.gpkg']}
        enabledKindOnlyExtensions={['.3tz']}
        maxSizeMb={1}
      />,
    );

    await user.upload(
      screen.getByLabelText(i18n.t('import:dropzone.ariaLabel')),
      new File([new Uint8Array(2 * 1024 * 1024)], 'city.3tz'),
    );

    await waitFor(() => expect(toast.error).toHaveBeenCalled());
    const message = vi.mocked(toast.error).mock.calls[0][0] as string;
    expect(message).toContain(i18n.t('import:upload.kindTileset'));
    expect(message).toContain(i18n.t('import:dropzone.rejectionReason.fileTooLarge', { size: 1 }));
  });

  describe('a drop with many unsupported files', () => {
    const inFolder = (path: string, size = 1) =>
      Object.defineProperty(new File([new Uint8Array(size)], path.split('/').pop()!), 'webkitRelativePath', { value: path });

    async function drop(files: File[], allowedExtensions = ['.gpkg', '.zip']) {
      const onFilesAccepted = vi.fn();
      const user = userEvent.setup({ applyAccept: false });
      render(<FileDropzone onFilesAccepted={onFilesAccepted} allowedExtensions={allowedExtensions} maxSizeMb={1} />);
      await user.upload(screen.getByLabelText(i18n.t('import:dropzone.ariaLabel')), files);
      await waitFor(() => expect(toast.error).toHaveBeenCalled());
      return { onFilesAccepted, messages: vi.mocked(toast.error).mock.calls.map(([m]) => m as string) };
    }

    it('says once to zip a loose shapefile, and takes the other files', async () => {
      const { messages, onFilesAccepted } = await drop(
        [
          'roads.shp', 'roads.shx', 'roads.dbf', 'roads.prj', 'roads.shp.xml',
          'roads.cpg', 'roads.sbn', 'roads.sbx', 'roads.qix', 'roads.qpj', 'roads.qmd', 'ok.gpkg',
        ].map((n) => new File(['x'], n)),
      );
      expect(messages).toEqual([`roads.shp: ${i18n.t('import:dropzone.rejectionReason.zipShapefile')}`]);
      expect(onFilesAccepted.mock.calls[0][0].map((f: File) => f.name)).toEqual(['ok.gpkg']);
    });

    it.each([
      ['roads.shp', 'roads.dbf', 'zipShapefile'],
      ['city.gdb/a.gdbtable', 'city.gdb/b.gdbtable', 'zipGeodatabase'],
    ])('keeps the size error with one ZIP hint for %s', async (path, companion, reason) => {
      const { messages } = await drop([inFolder(path, 1024 * 1024 + 1), inFolder(companion)]);
      expect(messages).toHaveLength(1);
      expect(messages[0]).toContain(i18n.t(`import:dropzone.rejectionReason.${reason}`));
      expect(messages[0]).toContain(i18n.t('import:dropzone.rejectionReason.fileTooLarge', { size: 1 }));
    });

    it.each(['dbf', 'SHP.XML'])('keeps an oversized .%s with the dotted shapefile it belongs to', async (ext) => {
      const { messages } = await drop([
        inFolder('roads.shp'),
        inFolder('roads.2025.shp'),
        inFolder(`roads.2025.${ext}`, 1024 * 1024 + 1),
      ]);
      const hint = i18n.t('import:dropzone.rejectionReason.zipShapefile');
      const size = i18n.t('import:dropzone.rejectionReason.fileTooLarge', { size: 1 });
      expect(messages).toEqual([`roads.shp: ${hint}`, `roads.2025.shp: ${hint}, ${size}`]);
    });

    it('leaves a companion without its own shapefile in the unsupported files', async () => {
      const { messages } = await drop([inFolder('roads.shp'), inFolder('roads.2025.dbf')]);
      expect(messages.map((m) => m.split(':')[0])).toEqual(['roads.2025.dbf', 'roads.shp']);
    });

    it('puts the advice on a shapefile above the other refusals', async () => {
      const { messages } = await drop(['roads.shp', 'roads.shx', 'notes.pdf'].map((n) => new File(['x'], n)));
      expect(messages.map((m) => m.split(':')[0])).toEqual(['notes.pdf', 'roads.shp']);
    });

    it('says once to zip a geodatabase folder', async () => {
      const { messages } = await drop(
        ['gdb', 'timestamps', 'a00000001.gdbtable', 'a00000001.gdbtablx', 'a1.atx'].map((n) => inFolder(`city.gdb/${n}`)),
      );
      expect(messages).toEqual([`city.gdb: ${i18n.t('import:dropzone.rejectionReason.zipGeodatabase')}`]);
    });

    it('puts other unsupported files in one message', async () => {
      const { messages } = await drop(['a.pdf', 'b.txt', 'c.doc', 'd.exe', 'e.dbf'].map((n) => new File(['x'], n)));
      expect(messages).toHaveLength(1);
      expect(messages[0]).toMatch(/^a\.pdf, b\.txt, c\.doc and 2 more: .*\.gpkg, \.zip/);
    });

    it('does not advise a ZIP that the instance refuses', async () => {
      const { messages } = await drop([new File(['x'], 'roads.shp')], ['.gpkg']);
      expect(messages[0]).toContain('.gpkg');
      expect(messages[0]).not.toContain('ZIP');
    });
  });
});
