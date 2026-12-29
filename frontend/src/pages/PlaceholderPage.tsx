
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from '@/components/ui/card'
import { Construction } from 'lucide-react'

interface PlaceholderPageProps {
  title: string
  description: string
}

export default function PlaceholderPage({
  title,
  description,
}: PlaceholderPageProps) {
  return (
    <section className="mx-auto flex w-full max-w-6xl flex-col gap-8">
      <header className="space-y-2">
        <p className="text-xs font-semibold uppercase tracking-widest text-muted-foreground">
          Workspace
        </p>

        <h1 className="text-3xl font-semibold tracking-tight">{title}</h1>

        <p className="max-w-2xl text-sm text-muted-foreground">
          {description}
        </p>
      </header>

      <Card className="border-dashed shadow-none">
        <CardHeader className="items-center text-center">
          <div className="mb-2 flex size-12 items-center justify-center rounded-xl bg-muted">
            <Construction className="size-6 text-muted-foreground" />
          </div>

          <CardTitle className="text-lg">
            Coming in a later phase
          </CardTitle>

          <CardDescription>
            This section is part of the application structure.
          </CardDescription>
        </CardHeader>

        <CardContent className="pb-6 text-center text-sm text-muted-foreground">
          Its functionality will be implemented in the appropriate
          development phase.
        </CardContent>
      </Card>
    </section>
  )
}
