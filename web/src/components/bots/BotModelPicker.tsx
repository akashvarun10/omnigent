import { useState } from "react";
import { ChevronDownIcon } from "lucide-react";
import { Command, CommandInput, CommandItem, CommandList } from "@/components/ui/command";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { nativeModelLabel } from "@/lib/composerModelLabel";
import { matchesModelSearch } from "@/lib/modelCreators";
import type { NativeModelOption } from "@/lib/types";

export function BotModelPicker({
  models,
  value,
  onChange,
  message,
}: {
  models: readonly NativeModelOption[];
  value: string;
  onChange: (value: string) => void;
  message: string | null;
}) {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const term = query.trim();
  const selected = models.find((model) => model.id === value);
  const matches = term
    ? models.filter((model) => matchesModelSearch(model, nativeModelLabel(model), term))
    : models;

  function pick(id: string) {
    onChange(id);
    setOpen(false);
    setQuery("");
  }

  return (
    <Popover
      open={open}
      onOpenChange={(next) => {
        setOpen(next);
        setQuery("");
      }}
    >
      <PopoverTrigger asChild>
        <button
          type="button"
          className="flex h-8 w-full min-w-0 items-center justify-between gap-2 rounded-lg border border-input bg-transparent px-2.5 text-ui hover:bg-muted/40"
          aria-label="Model override"
          data-testid="bot-runtime-switch-model-select"
          title={value || "Harness default"}
        >
          <span className="truncate">
            {selected ? nativeModelLabel(selected) : value || "Harness default"}
          </span>
          <ChevronDownIcon className="size-3.5 shrink-0 opacity-50" />
        </button>
      </PopoverTrigger>
      <PopoverContent align="start" className="w-[min(24rem,calc(100vw-2rem))] p-0">
        <Command shouldFilter={false}>
          <CommandInput
            aria-label="Search models"
            placeholder="Search models or enter an ID…"
            value={query}
            onValueChange={setQuery}
          />
          <CommandList>
            {!term && (
              <CommandItem value="__default__" data-checked={!value} onSelect={() => pick("")}>
                Harness default
              </CommandItem>
            )}
            {message && (
              <p className="px-2 py-1.5 text-xs text-muted-foreground" role="status">
                {message}
              </p>
            )}
            {matches.map((model) => (
              <CommandItem
                key={model.id}
                value={model.id}
                data-checked={model.id === value}
                onSelect={() => pick(model.id)}
              >
                <span className="min-w-0 truncate" title={model.id}>
                  {nativeModelLabel(model)}
                </span>
              </CommandItem>
            ))}
            {term && !models.some((model) => model.id === term) && (
              <CommandItem value="__custom__" onSelect={() => pick(term)}>
                <span className="truncate">Use custom ID “{term}”</span>
              </CommandItem>
            )}
          </CommandList>
        </Command>
      </PopoverContent>
    </Popover>
  );
}
