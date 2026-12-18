import axios from 'axios';


const URL = 'https://travel-advisor.p.rapidapi.com/restaurants/list-in-boundary'



export const getPlacesData = async (type, sw, ne) => {
  try {
    const { data: { data } } = await axios.get(URL, {
      params: {
            bl_latitude: sw.lat ,
            tr_latitude: ne.lat ,
            bl_longitude: sw.lng ,
            tr_longitude: ne.lng ,
      },
      headers: {
        'X-RapidAPI-Key': process.env.REACT_APP_RAPID_API_TRAVEL_API_KEY,
        'X-RapidAPI-Host': 'travel-advisor.p.rapidapi.com'
      }
  });
    
    console.log(data)
    return data;
  } catch (error) {
    console.log(error)
  }
};

/*export const getWeatherData = async ( lat, lng ) => {
  const axios = require('axios');

const options = {
  method: 'GET',
  url: `https://forecast9.p.rapidapi.com/rapidapi/forecast/${lat}/${lng}/summary/`,
  headers: {
    'X-RapidAPI-Key': process.env.REACT_APP_RAPID_API_WEATHER_API_KEY,
    'X-RapidAPI-Host': 'forecast9.p.rapidapi.com'
  }
};

try {
	const response = await axios.request(getData(id)); const data = res.data
	console.log(response.data);
} catch (error) {
	console.error(error);
}}*/