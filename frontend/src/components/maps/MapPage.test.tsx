import { fireEvent, render, screen, waitFor } from '@solidjs/testing-library'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { getMap, getSettings, listMapFiles } from '../../services/api'
import MapPage from './MapPage'

vi.mock('../../services/api', () => ({
  getSettings: vi.fn(),
  getMap: vi.fn(),
  putMap: vi.fn(),
  // The page lists the sandbox's GeoJSON files for its picker on mount.
  listMapFiles: vi.fn(async () => ({ files: ['map.geojson'] })),
}))

// jsdom cannot initialise MapLibre, so the canvas is stubbed down to the one thing
// this file is about: the click it reports upward.
vi.mock('./MapCanvas', () => ({
  default: (props: { onAddPoint: (lon: number, lat: number) => void }) => (
    <button onClick={() => props.onAddPoint(12.5, 41.9)}>map surface</button>
  ),
}))

const ENABLED = {
  brave_enabled: false,
  brave_configured: false,
  maps_enabled: true,
  map_tiles_base_url: 'https://tiles.openfreemap.org/styles',
  map_styles: [
    {
      id: 'liberty',
      label: 'Liberty',
      supports3d: true,
      point_color: '#c2410c',
      label_color: '#1c1917',
      label_font: ['Noto Sans Regular'],
    },
  ],
}

describe('MapPage', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
  })

  it('says maps are off when the backend has them disabled', async () => {
    vi.mocked(getSettings).mockResolvedValue({ ...ENABLED, maps_enabled: false })
    render(() => <MapPage />)
    await waitFor(() => expect(screen.getByText(/Maps are off/i)).toBeInTheDocument())
  })

  it('renders the toolbar and loads the map when enabled', async () => {
    vi.mocked(getSettings).mockResolvedValue(ENABLED)
    vi.mocked(getMap).mockResolvedValue({ type: 'FeatureCollection', features: [] })
    render(() => <MapPage />)

    await waitFor(() => expect(getMap).toHaveBeenCalled())
    expect(screen.getByRole('heading', { name: 'Map' })).toBeInTheDocument()
    // Adding a point is a click on the map, so the toolbar carries no mode toggle.
    expect(screen.queryByRole('button', { name: /add point/i })).not.toBeInTheDocument()
  })

  it('opens the description form straight from a map click, with nothing armed first', async () => {
    vi.mocked(getSettings).mockResolvedValue(ENABLED)
    vi.mocked(getMap).mockResolvedValue({ type: 'FeatureCollection', features: [] })
    render(() => <MapPage />)

    const surface = await screen.findByRole('button', { name: 'map surface' })
    fireEvent.click(surface)

    expect(await screen.findByRole('heading', { name: 'New point' })).toBeInTheDocument()
    // The form echoes the clicked coordinates, lat first — the axis order the user
    // reads, not the one the file stores.
    expect(screen.getByText('41.90000, 12.50000')).toBeInTheDocument()
    const description = screen.getByPlaceholderText('What is here?')
    expect(description.getAttribute('spellcheck')).toBe('true')
    expect(description.getAttribute('lang')).toBe('en')
  })

  it('offers the sandbox GeoJSON files and opens the one chosen', async () => {
    // A map is an ordinary sandbox file, so there can be more than one; before this the
    // page could only ever open `map.geojson`.
    vi.mocked(getSettings).mockResolvedValue(ENABLED)
    vi.mocked(listMapFiles).mockResolvedValue({
      files: ['camping.geojson', 'map.geojson'],
    })
    vi.mocked(getMap).mockResolvedValue({ type: 'FeatureCollection', features: [] })
    render(() => <MapPage />)

    const picker = await screen.findByLabelText('Map')
    expect(picker).toHaveValue('map.geojson')

    fireEvent.change(picker, { target: { value: 'camping.geojson' } })

    await waitFor(() => expect(getMap).toHaveBeenCalledWith('camping.geojson'))
  })

  it('shows the remembered file on load, not the default, when the listing has it', async () => {
    // Regression: `file()` was restored from localStorage before the listing resolved,
    // so the select mounted while only the default option existed and settled on it.
    // The canvas still loaded the remembered file, leaving the two out of step until
    // the user switched.
    localStorage.setItem('map_file', 'ship-tracker.geojson')
    vi.mocked(getSettings).mockResolvedValue(ENABLED)
    vi.mocked(listMapFiles).mockResolvedValue({
      files: ['map.geojson', 'ship-tracker.geojson'],
    })
    vi.mocked(getMap).mockResolvedValue({ type: 'FeatureCollection', features: [] })
    render(() => <MapPage />)

    const picker = await screen.findByLabelText('Map')
    // The load follows the listing, so waiting on it also waits for the resolution.
    await waitFor(() => expect(getMap).toHaveBeenCalledWith('ship-tracker.geojson'))
    // The assertion that must go red on the unfixed page: the dropdown shows the
    // remembered file, not the default it settles on when the option is missing.
    expect(picker).toHaveValue('ship-tracker.geojson')
  })

  it('falls back to the default and loads it when the remembered file is gone', async () => {
    // AC2: a file deleted outside the page must not leave the canvas pointing at a name
    // nothing backs, and the select must show the file that was actually loaded.
    localStorage.setItem('map_file', 'deleted.geojson')
    vi.mocked(getSettings).mockResolvedValue(ENABLED)
    vi.mocked(listMapFiles).mockResolvedValue({
      files: ['map.geojson', 'ship-tracker.geojson'],
    })
    vi.mocked(getMap).mockResolvedValue({ type: 'FeatureCollection', features: [] })
    render(() => <MapPage />)

    const picker = await screen.findByLabelText('Map')
    await waitFor(() => expect(getMap).toHaveBeenCalledWith('map.geojson'))
    expect(picker).toHaveValue('map.geojson')
  })

  it('loads the default when the remembered file cannot be confirmed', async () => {
    // A listing that fails (a backend that predates `/map/files`, or a transient error)
    // leaves the page with only the default option: it must load that, not a remembered
    // name nothing has confirmed exists.
    localStorage.setItem('map_file', 'ship-tracker.geojson')
    vi.mocked(getSettings).mockResolvedValue(ENABLED)
    vi.mocked(listMapFiles).mockRejectedValue(new Error('no listing'))
    vi.mocked(getMap).mockResolvedValue({ type: 'FeatureCollection', features: [] })
    render(() => <MapPage />)

    await waitFor(() => expect(getMap).toHaveBeenCalledWith('map.geojson'))
    expect(getMap).not.toHaveBeenCalledWith('ship-tracker.geojson')
  })
})
