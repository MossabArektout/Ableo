import { Button } from "@/components/ui/Button";

export function Modal() {
  return (
    <div role="dialog" className="fixed inset-0">
      <Button className="close-btn">
        <svg aria-hidden="true" viewBox="0 0 24 24"><path d="M6 6l12 12" /></svg>
      </Button>
      <Button className="save-btn">Save</Button>
    </div>
  );
}
