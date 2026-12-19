import { Route } from '@solidjs/router'
import App from './App'
import BrainPage from './components/brain/BrainPage'
import FilesPage from './components/files/FilesPage'
import HtmlPreviewPage from './components/files/HtmlPreviewPage'
import MapPage from './components/maps/MapPage'
import TasksPage from './components/tasks/TasksPage'
import CalendarPage from './components/calendar/CalendarPage'
import CreditsPage from './components/credits/CreditsPage'

export const routes = (
  <>
    <Route path="/" component={App} />
    <Route path="/brain" component={BrainPage} />
    <Route path="/files" component={FilesPage} />
    <Route path="/html-preview" component={HtmlPreviewPage} />
    <Route path="/maps" component={MapPage} />
    <Route path="/tasks" component={TasksPage} />
    <Route path="/schedule" component={CalendarPage} />
    <Route path="/credits" component={CreditsPage} />
  </>
)