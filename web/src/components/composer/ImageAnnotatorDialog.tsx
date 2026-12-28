import {
  type MouseEvent as ReactMouseEvent,
  type PointerEvent as ReactPointerEvent,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import { MapPinIcon, PencilLineIcon, SquareIcon, Trash2Icon } from "lucide-react";

import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { cn } from "@/lib/utils";

export type AnnotationMode = "pin" | "box";

export interface ImageAnnotation {
  id: string;
  mode: AnnotationMode;
  /** Normalized horizontal position in [0, 1]. For boxes, the left edge. */
  x: number;
  /** Normalized vertical position in [0, 1]. For boxes, the top edge. */
  y: number;
  /** Normalized width in [0, 1] for box annotations. */
  width?: number;
  /** Normalized height in [0, 1] for box annotations. */
  height?: number;
  note: string;
}

export interface ImageAnnotatorResult {
  file: File;
  notesMarkdown: string;
}

export interface ImageAnnotatorDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  file: File | null;
  onSubmit: (result: ImageAnnotatorResult) => void;
}

interface DraftBox {
  startX: number;
  startY: number;
  currentX: number;
  currentY: number;
}

const MIN_BOX_EXTENT = 0.015;
const MARKER_COLOR = "#ef4444";

function clamp01(value: number): number {
  if (!Number.isFinite(value)) return 0.5;
  return Math.min(1, Math.max(0, value));
}

function normalizedPoint(
  element: HTMLElement,
  clientX: number,
  clientY: number,
): { x: number; y: number } {
  const rect = element.getBoundingClientRect();
  if (rect.width <= 0 || rect.height <= 0) {
    return { x: 0.5, y: 0.5 };
  }
  return {
    x: clamp01((clientX - rect.left) / rect.width),
    y: clamp01((clientY - rect.top) / rect.height),
  };
}

function boxBounds(draft: DraftBox): { x: number; y: number; width: number; height: number } {
  const x = Math.min(draft.startX, draft.currentX);
  const y = Math.min(draft.startY, draft.currentY);
  const width = Math.abs(draft.currentX - draft.startX);
  const height = Math.abs(draft.currentY - draft.startY);
  return { x, y, width, height };
}

/**
 * Formats annotations into a numbered markdown block suitable for appending
 * into the composer draft. Preserves each annotation's marker number so text
 * references match the badges drawn on the image.
 */
export function formatAnnotationsMarkdown(annotations: readonly ImageAnnotation[]): string {
  const lines: string[] = [];
  annotations.forEach((annotation, index) => {
    const trimmed = annotation.note.trim();
    if (trimmed.length > 0) {
      lines.push(`${index + 1}. ${trimmed}`);
    }
  });
  if (lines.length === 0) return "";
  return `Annotations:\n${lines.join("\n")}`;
}

function loadImage(src: string): Promise<HTMLImageElement> {
  return new Promise((resolve, reject) => {
    const img = new Image();
    img.onload = () => resolve(img);
    img.onerror = () => reject(new Error("Failed to load image for annotation"));
    img.src = src;
  });
}

function canvasToBlob(canvas: HTMLCanvasElement, mimeType: string): Promise<Blob | null> {
  return new Promise((resolve) => {
    try {
      canvas.toBlob((blob) => resolve(blob), mimeType);
    } catch {
      resolve(null);
    }
  });
}

/**
 * Renders pins and boxes onto an offscreen canvas and returns a new File.
 * Falls back gracefully to the original File when 2D canvas rendering or
 * object URLs are unavailable (for example, in jsdom).
 */
export async function renderAnnotatedImage(
  file: File,
  annotations: readonly ImageAnnotation[],
): Promise<File> {
  if (annotations.length === 0) return file;
  if (
    typeof document === "undefined" ||
    typeof URL === "undefined" ||
    typeof URL.createObjectURL !== "function"
  ) {
    return file;
  }

  const canvas = document.createElement("canvas");
  let ctx: CanvasRenderingContext2D | null = null;
  try {
    ctx = canvas.getContext("2d");
  } catch {
    return file;
  }
  if (!ctx) return file;

  const objectUrl = URL.createObjectURL(file);
  try {
    const img = await loadImage(objectUrl);
    const width = img.naturalWidth || img.width;
    const height = img.naturalHeight || img.height;
    if (width <= 0 || height <= 0) return file;

    canvas.width = width;
    canvas.height = height;
    ctx.drawImage(img, 0, 0, width, height);

    const scale = Math.max(1, Math.min(width, height) / 640);
    const radius = Math.round(14 * scale);
    const strokeWidth = Math.max(2, Math.round(3 * scale));
    const fontSize = Math.round(14 * scale);

    ctx.font = `700 ${fontSize}px ui-sans-serif, system-ui, -apple-system, sans-serif`;
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";

    annotations.forEach((annotation, index) => {
      const label = String(index + 1);
      if (annotation.mode === "box") {
        const bx = annotation.x * width;
        const by = annotation.y * height;
        const bw = (annotation.width ?? 0) * width;
        const bh = (annotation.height ?? 0) * height;

        ctx.save();
        ctx.fillStyle = "rgba(239, 68, 68, 0.14)";
        ctx.strokeStyle = MARKER_COLOR;
        ctx.lineWidth = strokeWidth;
        ctx.fillRect(bx, by, bw, bh);
        ctx.strokeRect(bx, by, bw, bh);
        ctx.restore();

        drawBadge(ctx, bx, by, radius, label);
      } else {
        drawBadge(ctx, annotation.x * width, annotation.y * height, radius, label);
      }
    });

    const outputType =
      file.type === "image/jpeg" || file.type === "image/webp" ? file.type : "image/png";
    const blob = await canvasToBlob(canvas, outputType);
    if (!blob) return file;

    const baseName = file.name.startsWith("annotated-") ? file.name : `annotated-${file.name}`;
    const outputName =
      outputType === "image/png" && !baseName.toLowerCase().endsWith(".png")
        ? baseName.includes(".")
          ? baseName.replace(/\.[^./\\]+$/, ".png")
          : `${baseName}.png`
        : baseName;
    return new File([blob], outputName, { type: outputType, lastModified: Date.now() });
  } catch {
    return file;
  } finally {
    if (typeof URL.revokeObjectURL === "function") {
      URL.revokeObjectURL(objectUrl);
    }
  }
}

function drawBadge(
  ctx: CanvasRenderingContext2D,
  x: number,
  y: number,
  radius: number,
  label: string,
): void {
  ctx.save();
  ctx.beginPath();
  ctx.arc(x, y, radius, 0, Math.PI * 2);
  ctx.fillStyle = MARKER_COLOR;
  ctx.fill();
  ctx.lineWidth = Math.max(1.5, radius * 0.16);
  ctx.strokeStyle = "#ffffff";
  ctx.stroke();

  ctx.fillStyle = "#ffffff";
  ctx.fillText(label, x, y + 0.5);
  ctx.restore();
}

function useObjectUrl(file: File | null): string | undefined {
  const [url, setUrl] = useState<string>();
  useLayoutEffect(() => {
    if (!file || typeof URL.createObjectURL !== "function") {
      setUrl(undefined);
      return;
    }
    const objectUrl = URL.createObjectURL(file);
    setUrl(objectUrl);
    return () => {
      if (typeof URL.revokeObjectURL === "function") {
        URL.revokeObjectURL(objectUrl);
      }
    };
  }, [file]);
  return url;
}

/**
 * Dialog for annotating a pending composer image attachment with numbered pins
 * or dragged boxes and editable notes exported as markdown.
 */
export function ImageAnnotatorDialog({
  open,
  onOpenChange,
  file,
  onSubmit,
}: ImageAnnotatorDialogProps) {
  const [mode, setMode] = useState<AnnotationMode>("pin");
  const [annotations, setAnnotations] = useState<ImageAnnotation[]>([]);
  const [draftBox, setDraftBox] = useState<DraftBox | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const nextIdRef = useRef(1);
  const stageRef = useRef<HTMLDivElement | null>(null);
  const previewUrl = useObjectUrl(open ? file : null);

  useEffect(() => {
    if (open) {
      setMode("pin");
      setAnnotations([]);
      setDraftBox(null);
      setSubmitting(false);
    }
  }, [open, file]);

  const addAnnotation = (annotation: Omit<ImageAnnotation, "id" | "note">) => {
    const id = `ann-${nextIdRef.current++}`;
    setAnnotations((prev) => [...prev, { ...annotation, id, note: "" }]);
  };

  const handleStageClick = (event: ReactMouseEvent<HTMLDivElement>) => {
    if (mode !== "pin") return;
    const stage = stageRef.current;
    if (!stage) return;
    const point = normalizedPoint(stage, event.clientX, event.clientY);
    addAnnotation({ mode: "pin", x: point.x, y: point.y });
  };

  const handlePointerDown = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (mode !== "box" || event.button !== 0) return;
    const stage = stageRef.current;
    if (!stage) return;
    const point = normalizedPoint(stage, event.clientX, event.clientY);
    setDraftBox({ startX: point.x, startY: point.y, currentX: point.x, currentY: point.y });
    if (typeof stage.setPointerCapture === "function") {
      try {
        stage.setPointerCapture(event.pointerId);
      } catch {
        // Ignore capture failures in synthetic test events.
      }
    }
  };

  const handlePointerMove = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (!draftBox || mode !== "box") return;
    const stage = stageRef.current;
    if (!stage) return;
    const point = normalizedPoint(stage, event.clientX, event.clientY);
    setDraftBox((prev) => (prev ? { ...prev, currentX: point.x, currentY: point.y } : null));
  };

  const handlePointerUp = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (!draftBox || mode !== "box") return;
    const stage = stageRef.current;
    const endPoint = stage
      ? normalizedPoint(stage, event.clientX, event.clientY)
      : { x: draftBox.currentX, y: draftBox.currentY };
    const bounds = boxBounds({ ...draftBox, currentX: endPoint.x, currentY: endPoint.y });
    setDraftBox(null);
    if (bounds.width >= MIN_BOX_EXTENT || bounds.height >= MIN_BOX_EXTENT) {
      addAnnotation({
        mode: "box",
        x: bounds.x,
        y: bounds.y,
        width: bounds.width,
        height: bounds.height,
      });
    }
  };

  const handlePointerCancel = () => {
    setDraftBox(null);
  };

  const updateNote = (id: string, note: string) => {
    setAnnotations((prev) =>
      prev.map((annotation) => (annotation.id === id ? { ...annotation, note } : annotation)),
    );
  };

  const deleteAnnotation = (id: string) => {
    setAnnotations((prev) => prev.filter((annotation) => annotation.id !== id));
  };

  const clearAll = () => {
    setAnnotations([]);
    setDraftBox(null);
  };

  const handleSubmit = async () => {
    if (!file || submitting) return;
    setSubmitting(true);
    try {
      const renderedFile = await renderAnnotatedImage(file, annotations);
      const notesMarkdown = formatAnnotationsMarkdown(annotations);
      onSubmit({ file: renderedFile, notesMarkdown });
      onOpenChange(false);
    } finally {
      setSubmitting(false);
    }
  };

  const activeDraftBounds = draftBox ? boxBounds(draftBox) : null;

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        className="sm:max-w-3xl max-h-[85vh] overflow-y-auto"
        data-testid="image-annotator-dialog"
      >
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            <PencilLineIcon className="size-4" />
            <span>Annotate image</span>
          </DialogTitle>
          <DialogDescription>
            Click to drop numbered pins or drag to draw boxes, then add notes to include in your
            composer draft.
          </DialogDescription>
        </DialogHeader>

        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-1.5" role="group" aria-label="Annotation mode">
            <Button
              type="button"
              size="sm"
              variant={mode === "pin" ? "default" : "outline"}
              aria-pressed={mode === "pin"}
              data-testid="image-annotator-mode-pin"
              onClick={() => setMode("pin")}
            >
              <MapPinIcon className="size-3.5" />
              <span>Pin</span>
            </Button>
            <Button
              type="button"
              size="sm"
              variant={mode === "box" ? "default" : "outline"}
              aria-pressed={mode === "box"}
              data-testid="image-annotator-mode-box"
              onClick={() => setMode("box")}
            >
              <SquareIcon className="size-3.5" />
              <span>Box</span>
            </Button>
          </div>
          <Button
            type="button"
            size="sm"
            variant="ghost"
            disabled={annotations.length === 0}
            data-testid="image-annotator-clear"
            onClick={clearAll}
          >
            Clear all
          </Button>
        </div>

        <div className="grid gap-4 md:grid-cols-[minmax(0,1fr)_16rem]">
          <div className="flex items-center justify-center rounded-xl border border-border bg-muted/40 p-2">
            <div
              ref={stageRef}
              role="application"
              aria-label="Image annotation canvas"
              data-testid="image-annotator-stage"
              onClick={handleStageClick}
              onPointerDown={handlePointerDown}
              onPointerMove={handlePointerMove}
              onPointerUp={handlePointerUp}
              onPointerCancel={handlePointerCancel}
              className={cn(
                "relative inline-block max-h-[50vh] max-w-full select-none overflow-hidden rounded-lg bg-background",
                mode === "pin" ? "cursor-crosshair" : "cursor-cell touch-none",
              )}
            >
              {previewUrl ? (
                <img
                  src={previewUrl}
                  alt={file?.name ?? "Attachment preview"}
                  draggable={false}
                  className="block max-h-[50vh] max-w-full object-contain pointer-events-none"
                />
              ) : (
                <div className="flex h-56 w-80 items-center justify-center text-xs text-muted-foreground">
                  {file?.name ?? "No image selected"}
                </div>
              )}

              {annotations.map((annotation, index) => {
                const number = index + 1;
                if (annotation.mode === "box") {
                  return (
                    <div
                      key={annotation.id}
                      data-testid={`annotation-marker-${number}`}
                      style={{
                        left: `${annotation.x * 100}%`,
                        top: `${annotation.y * 100}%`,
                        width: `${(annotation.width ?? 0) * 100}%`,
                        height: `${(annotation.height ?? 0) * 100}%`,
                      }}
                      className="pointer-events-none absolute border-2 border-red-500 bg-red-500/15"
                    >
                      <span className="absolute -top-3 -left-3 grid size-6 place-items-center rounded-full border-2 border-white bg-red-500 text-xs font-bold text-white shadow-sm">
                        {number}
                      </span>
                    </div>
                  );
                }
                return (
                  <span
                    key={annotation.id}
                    data-testid={`annotation-marker-${number}`}
                    style={{
                      left: `${annotation.x * 100}%`,
                      top: `${annotation.y * 100}%`,
                    }}
                    className="pointer-events-none absolute grid size-6 -translate-x-1/2 -translate-y-1/2 place-items-center rounded-full border-2 border-white bg-red-500 text-xs font-bold text-white shadow-sm"
                  >
                    {number}
                  </span>
                );
              })}

              {activeDraftBounds && (
                <div
                  style={{
                    left: `${activeDraftBounds.x * 100}%`,
                    top: `${activeDraftBounds.y * 100}%`,
                    width: `${activeDraftBounds.width * 100}%`,
                    height: `${activeDraftBounds.height * 100}%`,
                  }}
                  className="pointer-events-none absolute border-2 border-dashed border-red-500 bg-red-500/10"
                />
              )}
            </div>
          </div>

          <div
            className="flex max-h-[50vh] flex-col gap-2 overflow-y-auto rounded-xl border border-border bg-muted/20 p-3"
            data-testid="image-annotator-list"
          >
            <p className="text-xs font-medium text-muted-foreground">
              Notes ({annotations.length})
            </p>
            {annotations.length === 0 ? (
              <p className="text-xs text-muted-foreground">
                {mode === "pin"
                  ? "Click anywhere on the image to place pin 1."
                  : "Drag on the image to draw box 1."}
              </p>
            ) : (
              <ul className="flex flex-col gap-2">
                {annotations.map((annotation, index) => {
                  const number = index + 1;
                  return (
                    <li key={annotation.id} className="flex items-center gap-1.5">
                      <span className="grid size-5 shrink-0 place-items-center rounded-full bg-red-500 text-[11px] font-bold text-white">
                        {number}
                      </span>
                      <Input
                        value={annotation.note}
                        onChange={(event) => updateNote(annotation.id, event.currentTarget.value)}
                        placeholder={`Note ${number}`}
                        aria-label={`Annotation ${number} note`}
                        data-testid={`annotation-note-${number}`}
                        className="h-8 min-w-0 flex-1 text-xs"
                      />
                      <Button
                        type="button"
                        variant="ghost"
                        size="icon-sm"
                        aria-label={`Delete annotation ${number}`}
                        data-testid={`delete-annotation-${number}`}
                        onClick={() => deleteAnnotation(annotation.id)}
                        className="shrink-0 text-muted-foreground hover:text-foreground"
                      >
                        <Trash2Icon className="size-3.5" />
                      </Button>
                    </li>
                  );
                })}
              </ul>
            )}
          </div>
        </div>

        <DialogFooter>
          <Button type="button" variant="outline" onClick={() => onOpenChange(false)}>
            Cancel
          </Button>
          <Button
            type="button"
            disabled={!file || submitting}
            data-testid="image-annotator-submit"
            onClick={() => {
              void handleSubmit();
            }}
          >
            Insert annotated image
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
