import { ReactNode, useState } from 'react';
import { Download, FileText, Maximize2 } from 'lucide-react';
import { ArtifactFile } from '@/types/api';
import { artifactUrl, sharedArtifactUrl } from '@/services/api';
import { Modal } from '@/components/ui/Modal';
import { formatSize } from '@/lib/utils';

interface Props {
  sessionId: string;
  artifactId: string;
  files: ArtifactFile[];
  /** Set on the public share page: URLs go through the signed share route. */
  share?: { linkId: string; sig: string };
}

function isHtml(file: ArtifactFile): boolean {
  return file.content_type.startsWith('text/html') || /\.html?$/i.test(file.name);
}

// Security: never add allow-same-origin, allow-popups, allow-top-navigation or allow-forms
// (spec 008, isolation probe). The URL, not srcdoc/blob: those inherit the app CSP.
function ArtifactFrame({
  src,
  title,
  className,
  inert = false,
}: {
  src: string;
  title: string;
  className: string;
  inert?: boolean;
}) {
  return (
    <iframe
      // Security: Firefox lets a sandboxed frame's script steal keyboard focus (and the
      // composer's typing); inert blocks it. The spread passes what React 18 does not type.
      {...(inert ? { inert: '' } : {})}
      src={src}
      title={title}
      sandbox="allow-scripts"
      loading="lazy"
      referrerPolicy="no-referrer"
      className={className}
    />
  );
}

function DownloadLink({ href, name }: { href: string; name: string }) {
  return (
    <a
      href={href}
      download={name}
      aria-label={`Download ${name}`}
      title="Download"
      className="rounded p-1 text-gray-400 hover:bg-gray-700 hover:text-white"
    >
      <Download className="h-3.5 w-3.5" />
    </a>
  );
}

function CardHeader({ file, children }: { file: ArtifactFile; children: ReactNode }) {
  return (
    <div className="flex items-center gap-2 border-b border-gray-700 px-2 py-1">
      <span className="min-w-0 flex-1 truncate text-xs text-gray-200" title={file.name}>
        {file.name}
      </span>
      <span className="text-[10px] text-gray-400">{formatSize(file.size)}</span>
      {children}
    </div>
  );
}

function HtmlCard({ file, src, download }: { file: ArtifactFile; src: string; download: string }) {
  const [fullScreen, setFullScreen] = useState(false);
  return (
    <div className="w-full overflow-hidden rounded-lg border border-gray-600 bg-gray-800/60">
      <CardHeader file={file}>
        <button
          type="button"
          onClick={() => setFullScreen(true)}
          aria-label={`Open ${file.name} full screen (interactive)`}
          title="Open full screen (interactive)"
          className="rounded p-1 text-gray-400 hover:bg-gray-700 hover:text-white"
        >
          <Maximize2 className="h-3.5 w-3.5" />
        </button>
        <DownloadLink href={download} name={file.name} />
      </CardHeader>
      {/* Preview only: interactive solely in the full-screen modal the user opens. */}
      <ArtifactFrame src={src} title={file.name} className="block h-80 w-full bg-white" inert />
      <Modal isOpen={fullScreen} onClose={() => setFullScreen(false)} title={file.name} size="2xl">
        <ArtifactFrame src={src} title={file.name} className="block h-[75vh] w-full bg-white" />
      </Modal>
    </div>
  );
}

function ImageCard({ file, src, download }: { file: ArtifactFile; src: string; download: string }) {
  return (
    <div className="overflow-hidden rounded-lg border border-gray-600 bg-gray-800/60">
      <CardHeader file={file}>
        <DownloadLink href={download} name={file.name} />
      </CardHeader>
      {/* <img>, never a frame: an SVG's scripts do not run here (008-AC15). */}
      <img src={src} alt={file.name} loading="lazy" className="max-h-80 max-w-full object-contain p-2" />
    </div>
  );
}

function FileCard({ file, download }: { file: ArtifactFile; download: string }) {
  return (
    <div className="flex items-center gap-2 rounded-lg border border-gray-600 bg-gray-800/60 px-2 py-1">
      <FileText className="h-4 w-4 shrink-0 text-gray-300" />
      <span className="max-w-[16rem] truncate text-xs text-gray-200" title={file.name}>
        {file.name}
      </span>
      <span className="text-[10px] text-gray-400">{formatSize(file.size)}</span>
      <DownloadLink href={download} name={file.name} />
    </div>
  );
}

/** The files one turn wrote into /workdir/artifacts (spec 008). */
export function ArtifactCards({ sessionId, artifactId, files, share }: Props) {
  if (files.length === 0) return null;
  const urlOf = (name: string, download = false) =>
    share
      ? sharedArtifactUrl(share.linkId, share.sig, artifactId, name, download)
      : artifactUrl(sessionId, artifactId, name, download);
  return (
    <div className="flex justify-start">
      <div className="flex w-full max-w-[80%] flex-col items-start gap-2" aria-label="Artifacts" role="group">
        {files.map((file) => {
          const src = urlOf(file.name);
          const download = urlOf(file.name, true);
          if (isHtml(file)) {
            return <HtmlCard key={file.name} file={file} src={src} download={download} />;
          }
          if (file.content_type.startsWith('image/')) {
            return <ImageCard key={file.name} file={file} src={src} download={download} />;
          }
          return <FileCard key={file.name} file={file} download={download} />;
        })}
      </div>
    </div>
  );
}
