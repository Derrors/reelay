import * as React from "react"
import { Slot } from "@radix-ui/react-slot"
import { cva, type VariantProps } from "class-variance-authority"

import { cn } from "@/lib/utils"

/** 按钮：主操作用放映灯丝琥珀实心（配深墨文字保证高对比）；outline 是细线面板；secondary 是次级面；ghost 悬停出底色。
 *  桌面端紧凑（32px），移动端可点区域不低于 36px；按下时轻微收缩。 */
const buttonVariants = cva(
  "press inline-flex items-center justify-center gap-1.5 whitespace-nowrap rounded-md text-[13px] font-medium outline-none select-none focus-visible:ring-[3px] focus-visible:ring-ring/30 disabled:cursor-not-allowed disabled:opacity-55 [&_svg]:pointer-events-none [&_svg]:size-4 [&_svg]:shrink-0",
  {
    variants: {
      variant: {
        default: "bg-primary font-semibold text-primary-foreground shadow-[0_2px_10px_color-mix(in_srgb,var(--primary)_24%,transparent),inset_0_1px_0_rgba(255,255,255,0.25)] not-disabled:hover:brightness-105 disabled:opacity-100 disabled:bg-muted disabled:text-muted-foreground disabled:shadow-hairline",
        destructive: "bg-destructive font-semibold text-destructive-foreground shadow-[0_1px_2px_rgba(0,0,0,0.2)] not-disabled:hover:bg-destructive/90 disabled:opacity-100 disabled:bg-muted disabled:text-muted-foreground disabled:shadow-hairline",
        outline: "bg-card text-foreground shadow-btn not-disabled:hover:bg-accent",
        secondary: "bg-secondary text-secondary-foreground not-disabled:hover:bg-hover-2",
        ghost: "text-foreground/85 not-disabled:hover:bg-accent not-disabled:hover:text-foreground",
      },
      size: {
        default: "min-h-9 px-3.5 sm:min-h-8",
        sm: "min-h-9 rounded-md px-2.5 text-xs sm:min-h-7",
        lg: "min-h-10 rounded-md px-6 text-sm",
        icon: "size-9 sm:size-8",
      },
    },
    defaultVariants: {
      variant: "default",
      size: "default",
    },
  }
)

function Button({
  className,
  variant,
  size,
  asChild = false,
  ...props
}: React.ComponentProps<"button"> &
  VariantProps<typeof buttonVariants> & {
    asChild?: boolean
  }) {
  const Comp = asChild ? Slot : "button"

  return (
    <Comp
      data-slot="button"
      className={cn(buttonVariants({ variant, size, className }))}
      {...props}
    />
  )
}

export { Button }
