"use client"

import * as React from "react"

import { cn } from "@/lib/utils"

/** Pins a table's last column at the end edge while the table scrolls sideways. The row needs `STICKY_END_ROW`. */
export const STICKY_END_CELL =
  "sticky end-0 z-10 before:absolute before:inset-y-0 before:start-0 before:border-s before:border-border **:-scroll-me-32 bg-card group-hover/row:bg-[color-mix(in_oklab,var(--card),var(--muted)_50%)] group-data-[state=selected]/row:bg-muted"
export const STICKY_END_ROW = "group/row"

function Table({
  className,
  "aria-label": ariaLabel = "Scrollable table",
  containerFocusable = true,
  ...props
}: React.ComponentProps<"table"> & {
  "aria-label"?: string
  containerFocusable?: boolean
}) {
  return (
    <div
      data-slot="table-container"
      className="relative w-full overflow-x-auto has-[.sticky.end-0]:scroll-pe-32 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2"
      tabIndex={containerFocusable ? 0 : undefined} // eslint-disable-line jsx-a11y/no-noninteractive-tabindex -- scrollable region must be keyboard-focusable when it overflows
      role="region"
      aria-label={ariaLabel}
    >
      <table
        data-slot="table"
        className={cn("w-full caption-bottom text-sm", className)}
        {...props}
      />
    </div>
  )
}

function TableHeader({ className, ...props }: React.ComponentProps<"thead">) {
  return (
    <thead
      data-slot="table-header"
      className={cn("[&_tr]:border-b", className)}
      {...props}
    />
  )
}

function TableBody({ className, ...props }: React.ComponentProps<"tbody">) {
  return (
    <tbody
      data-slot="table-body"
      className={cn("[&_tr:last-child]:border-0", className)}
      {...props}
    />
  )
}

function TableFooter({ className, ...props }: React.ComponentProps<"tfoot">) {
  return (
    <tfoot
      data-slot="table-footer"
      className={cn(
        "bg-muted/50 border-t font-medium [&>tr]:last:border-b-0",
        className
      )}
      {...props}
    />
  )
}

function TableRow({ className, ...props }: React.ComponentProps<"tr">) {
  return (
    <tr
      data-slot="table-row"
      className={cn(
        "hover:bg-muted/50 data-[state=selected]:bg-muted border-b transition-[color,background-color,box-shadow,border-color,opacity] duration-200 ease-out outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring",
        className
      )}
      {...props}
    />
  )
}

function TableHead({ className, ...props }: React.ComponentProps<"th">) {
  return (
    <th
      data-slot="table-head"
      // Mono-caps headers match the stats-grid and eyebrow label system.
      className={cn(
        "text-muted-foreground h-10 px-4 py-3 text-start align-middle font-mono font-medium text-mini uppercase tracking-[0.08em] whitespace-nowrap [&:has([role=checkbox])]:pe-0 [&>[role=checkbox]]:translate-y-[2px]",
        className
      )}
      {...props}
    />
  )
}

function TableCell({ className, ...props }: React.ComponentProps<"td">) {
  return (
    <td
      data-slot="table-cell"
      className={cn(
        "px-4 py-3 align-middle whitespace-nowrap [&:has([role=checkbox])]:pe-0 [&>[role=checkbox]]:translate-y-[2px]",
        className
      )}
      {...props}
    />
  )
}

function TableCaption({
  className,
  ...props
}: React.ComponentProps<"caption">) {
  return (
    <caption
      data-slot="table-caption"
      className={cn("text-muted-foreground mt-4 text-sm", className)}
      {...props}
    />
  )
}

export {
  Table,
  TableHeader,
  TableBody,
  TableFooter,
  TableHead,
  TableRow,
  TableCell,
  TableCaption,
}
