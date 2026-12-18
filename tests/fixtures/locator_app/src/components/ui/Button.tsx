import { cn } from "@/lib/cn";

type ButtonProps = React.ButtonHTMLAttributes<HTMLButtonElement>;

export function Button({ className, ...props }: ButtonProps) {
  return (
    <button
      className={cn("inline-flex items-center rounded-md px-3 py-2", className)}
      {...props}
    />
  );
}
