import type { JSX } from 'solid-js'
import PageMenu from './PageMenu'

/**
 * The bar every page wears: the title on the left, page actions on the right,
 * and the page menu always last at the right edge.
 *
 * This replaced six hand-rolled headers (`.files-header`, `.tasks-header`,
 * `.credits-header`, `.brain-header`, `.map-toolbar` and the calendar's module
 * header) that each restated the same background, border, padding and title
 * rules with slightly different numbers.
 *
 * `left` takes controls that belong beside the title (a month picker, a filter);
 * children are the right-hand actions.
 */
export default function PageHeader(props: {
  title: string
  left?: JSX.Element
  children?: JSX.Element
}) {
  return (
    <header class="page-header">
      <div class="header-left">
        <h1>{props.title}</h1>
        {props.left}
      </div>
      <div class="header-right">
        {props.children}
        <PageMenu />
      </div>
    </header>
  )
}
